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

from capture import (
    TurnCapture, _COMMAND_RE, _atomic_write_json, _load_settings,
    bind_first_turn_spawn, format_signals, msgs, record_failure, shared, spquotes, terminal_types,
)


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
        shared.parse_iso_z(text)
    except ValueError:
        return None
    return text


def capture_transcript(cap: TurnCapture, path: Path, conversation: str, continuation: bool, *,
                       open_incomplete: bool = True, is_helper: bool = False) -> list[tuple[int, str]]:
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
            unanswered: list[tuple[int, str]] = []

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
                        return []
                    if answer and (prompt or continuation):
                        finish(offset)
                        return []
                    if prompt and not answer and not (saved_pending and prompt.rstrip() == saved_pending):
                        return unanswered
                    return []
                row = json.loads(raw)
                content = row.get("content")
                if row.get("type") == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
                    if not isinstance(content, str) or not content.strip():
                        raise ValueError("explicit input without text")
                    text = _unwrap_prompt(content)
                    at = _row_time(row)
                    end_offset = stream.tell()
                    if prompt:
                        if answer or (saved_pending and prompt.rstrip() == saved_pending):
                            finish(offset)
                            prompt, prompt_at, answer, answer_at = text, at, "", None
                            unanswered = [(end_offset, text)]
                        else:
                            # Two consecutive USER_INPUTs before any reply merge into one turn
                            # instead of emitting a phantom "(reply not in transcript)".
                            prompt = f"{prompt}\n\n{text}"
                            prompt_at = prompt_at or at
                            unanswered.append((end_offset, text))
                    else:
                        prompt, prompt_at, answer, answer_at = text, at, "", None
                        unanswered = [(end_offset, text)]
                elif is_helper and row.get("type") == "SYSTEM_MESSAGE" and row.get("source") == "SYSTEM":
                    _sender, text = shared.antigravity_subagent_message(content)
                    if text:
                        at = _row_time(row)
                        end_offset = stream.tell()
                        if prompt:
                            if answer or (saved_pending and prompt.rstrip() == saved_pending):
                                finish(offset)
                                prompt, prompt_at, answer, answer_at = text, at, "", None
                                unanswered = [(end_offset, text)]
                            else:
                                prompt = f"{prompt}\n\n{text}"
                                prompt_at = prompt_at or at
                                unanswered.append((end_offset, text))
                        else:
                            prompt, prompt_at, answer, answer_at = text, at, "", None
                            unanswered = [(end_offset, text)]
                elif ((prompt or continuation) and row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
                      and row.get("status") == "DONE" and not row.get("tool_calls") and isinstance(content, str)):
                    answer = content
                    answer_at = _row_time(row)


def _preview_operator_prompt(root: Path, agent: str, prompt: str, folder: Path | None = None) -> str:
    """Apply the same non-operator / SP-message classification that capture.open_turn
    applies to chat.md, without consuming ledger markers (open_turn consumes them on Stop)."""
    return msgs.preview_operator_prompt(root, agent, prompt, folder=folder)


def _prompt_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _pre_turn_signals(
    cap: TurnCapture, prompt: str, root: Path, project: str, agent: str, *,
    unanswered: list[tuple[int, str]] | None = None, transcript_path: str = "",
    is_helper: bool = False, session_ref: str = "",
) -> dict:
    ident = None
    team_enabled = bool(_load_settings(root).get("team_enabled"))
    with cap._meta_lock():
        meta = cap._load_meta()
        changed = False
        if not meta.get("identity_told"):
            meta["identity_told"] = True
            changed = True
            now = datetime.now()
            ident = {"agent_id": agent, "project": project, "date": f"{now:%y%m-%d}", "time": f"{now:%H:%M}"}
        turn_number = int(meta.get("message_count", 0)) + 1
        helper = is_helper or bool(meta.get("helper"))
        if helper:
            if meta.pop("inflight_prompt", None) is not None:
                changed = True
            if meta.pop("unanswered_pos", None) is not None:
                changed = True
            if changed:
                _atomic_write_json(cap.meta_path, meta)
            return {
                "turn_number": turn_number,
                "identity": ident,
                "commands": [],
                "task_where": None,
                "messages": [],
            }
        tp = meta.get("transcript_pos") or {}
        base_pos = int(tp.get("pos") or 0) if isinstance(tp, dict) and tp.get("path") == transcript_path else 0
        saved_un = meta.get("unanswered_pos")
        prev_pos = (
            int(saved_un.get("pos") or 0)
            if isinstance(saved_un, dict) and saved_un.get("path") == transcript_path
            and int(saved_un.get("pos") or 0) >= base_pos
            else base_pos
        )
        sig_hash = _prompt_hash(prompt) if prompt else ""
        prev_inflight = meta.get("inflight_prompt")
        has_new_flushed = bool(unanswered) and unanswered[-1][0] > prev_pos
        same_active_signal = (
            bool(sig_hash)
            and not has_new_flushed
            and isinstance(prev_inflight, dict)
            and prev_inflight.get("turn") == turn_number
            and prev_inflight.get("signal_hash") == sig_hash
            and isinstance(prev_inflight.get("text"), str)
        )
        raw_quote_spans: tuple[tuple[int, int], ...] = ()
        if same_active_signal:
            # Repeat signal (e.g. retried PreInvocation(0) or BeforeAgent beside
            # PreInvocation(0)) for the same active turn key: reuse the preview
            # already computed for this turn without appending the prompt again.
            operator_prompt = str(prev_inflight["text"])
            saved_spans = prev_inflight.get("quote_spans") if isinstance(prev_inflight, dict) else None
            if (
                isinstance(saved_spans, list)
                and spquotes is not None
                and isinstance(prev_inflight, dict)
                and prev_inflight.get("quote_sha") == spquotes.text_sha(operator_prompt)
            ):
                raw_quote_spans = tuple(
                    (int(sp[0]), int(sp[1]))
                    for sp in saved_spans
                    if isinstance(sp, (list, tuple)) and len(sp) == 2
                )
        else:
            if unanswered:
                last_end, last_text = unanswered[-1]
                clean_last = last_text.encode("utf-8", "replace").decode("utf-8")
                already_flushed = bool(prompt) and last_end > prev_pos and clean_last == prompt
                parts = [t.encode("utf-8", "replace").decode("utf-8") for _, t in unanswered]
                if prompt and not already_flushed:
                    parts.append(prompt)
                merged = "\n\n".join(parts)
                new_un = {"path": transcript_path, "pos": last_end}
                if meta.get("unanswered_pos") != new_un:
                    meta["unanswered_pos"] = new_un
                    changed = True
            else:
                merged = prompt
                if meta.pop("unanswered_pos", None) is not None:
                    changed = True
            operator_prompt = _preview_operator_prompt(root, agent, merged, cap.folder)
            if operator_prompt:
                found_quotes = cap._find_quote_spans(operator_prompt, turn=turn_number, meta=meta)
                raw_quote_spans = tuple((sp.start, sp.end) for sp in found_quotes)
                want_inflight = {
                    "turn": turn_number,
                    "text": operator_prompt,
                    "at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                    "signal_hash": sig_hash,
                }
                if raw_quote_spans and spquotes is not None:
                    want_inflight["quote_spans"] = [list(sp) for sp in raw_quote_spans]
                    want_inflight["quote_sha"] = spquotes.text_sha(operator_prompt)
                if not (
                    isinstance(prev_inflight, dict)
                    and prev_inflight.get("turn") == turn_number
                    and prev_inflight.get("text") == operator_prompt
                    and prev_inflight.get("signal_hash") == sig_hash
                    and prev_inflight.get("quote_spans") == want_inflight.get("quote_spans")
                ):
                    meta["inflight_prompt"] = want_inflight
                    changed = True
                if meta.get("capture") == "import" and not meta.get("live_from"):
                    meta["live_from"] = turn_number
                    changed = True
                if turn_number == 1 and bind_first_turn_spawn(
                    meta,
                    operator_prompt,
                    session_ref or str(meta.get("session_ref") or ""),
                    team_enabled=team_enabled,
                ):
                    changed = True
            elif meta.pop("inflight_prompt", None) is not None:
                changed = True
        if changed:
            _atomic_write_json(cap.meta_path, meta)
    said = shared.command_text(operator_prompt, quote_spans=raw_quote_spans) if operator_prompt else ""
    commands = list(dict.fromkeys(" ".join(m.group(1).lower().split()) for m in _COMMAND_RE.finditer(said)))
    if "sudo" in commands and not shared.standalone_operator_tag(operator_prompt, "#sudo"):
        commands.remove("sudo")
    memory_toggle = shared.memory_tag_command(operator_prompt, quote_spans=raw_quote_spans) if operator_prompt else None
    if memory_toggle is not None and not same_active_signal:
        cap.apply_memory_tag(memory_toggle)
    inherit_notices: list[str] = []
    if ("inherit" in commands or "inherit-off" in commands) and operator_prompt and not same_active_signal:
        inherit_notices = cap.apply_inherit_commands(
            operator_prompt,
            turn_number=turn_number,
            session_ref=agent,
            transcript_path=transcript_path,
            quote_spans=raw_quote_spans,
        )
    restore_notice = ""
    if operator_prompt and not same_active_signal and cap._has_pending_restore_file():
        restore_notice = cap.run_pending_memory_restore(via="prompt", turn_number=turn_number)
    team_answer = ""
    team_command = ""
    if operator_prompt and (any(c in shared.TEAM_COMMANDS for c in commands) or cap.has_pending_team_ask()):
        settled = cap.settle_team_turn(
            operator_prompt,
            turn_number=turn_number,
            session_ref=session_ref,
            quote_spans=raw_quote_spans,
        )
        if settled.get("handled") and settled.get("answer"):
            team_answer = str(settled["answer"])
            team_command = str(settled.get("command") or "team")
    task_cmd = any(c == "task" or c.startswith("now") for c in commands)
    where_sig = cap._task_where(said) if task_cmd else None
    waiting = msgs.claim_for_hook(root, agent, folder=cap.folder) if operator_prompt else []
    if waiting:
        cap.note_turn_incoming(turn_number, [str(m.get("id") or "") for m in waiting])
    memory_rem = cap.memory_reminder(turn_number) if (operator_prompt and not same_active_signal) else ""
    out = {
        "turn_number": turn_number,
        "identity": ident,
        "commands": commands,
        "team_answer": team_answer or None,
        "team_command": team_command or None,
        "task_where": where_sig,
        "messages": waiting,
        "memory_reminder": memory_rem or None,
        "memory_toggle": memory_toggle,
        "inherit_notices": inherit_notices or None,
        "memory_restore_notice": restore_notice or None,
    }
    if "carry-brief" in commands:
        cap.apply_carry_brief_gate(out)
    return out


def _helper_signal(event: dict, conversation: str) -> tuple[str, str, str]:
    kind, parent_conv = shared.antigravity_helper_kind(event, conversation)
    if not kind and not event.get("parentConversationId") and not event.get("rootConversationId"):
        if event.get("transcriptPath"):
            try:
                resolved = _transcript_path(event, conversation)
            except ValueError:
                resolved = None
            if resolved is not None and resolved.is_file():
                parent_conv = shared.antigravity_transcript_parent(resolved, conversation)
                if parent_conv:
                    kind = "antigravity-subagent"
    if kind and parent_conv:
        return kind, "ag-" + parent_conv[:8], "session"
    return kind, "", ""


def _drop_breadcrumb(root: Path, workspace: str, conversation: str) -> None:
    if not workspace:
        return
    try:
        sessions = root / ".sessions"
        digest = shared.folder_digest(workspace)
        mine = sessions / digest
        crumb = mine / f"{conversation}.json"
        if crumb.is_file():
            crumb.unlink()
        root_crumb = sessions / f"{digest}.json"
        if root_crumb.is_file():
            try:
                got = json.loads(root_crumb.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                got = None
            agent = "ag-" + conversation[:8]
            if isinstance(got, dict) and (
                str(got.get("session_id") or "").lower() == conversation.lower()
                or str(got.get("agent_id") or "") == agent
            ):
                replacement: dict | None = None
                if mine.is_dir():
                    for other in mine.glob("*.json"):
                        try:
                            cand = json.loads(other.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            continue
                        cand_aid = str(cand.get("agent_id") or "")
                        cand_proj = str(cand.get("project") or "")
                        if (isinstance(cand, dict) and cand.get("helper") is not True
                                and cand_aid != agent
                                and not (cand_aid and cand_proj and TurnCapture(root, cand_proj, cand_aid).is_helper())
                                and (replacement is None or float(cand.get("at") or 0) > float(replacement.get("at") or 0))):
                            replacement = {k: v for k, v in cand.items() if k != "pids"}
                if replacement is not None:
                    _atomic_write_json(root_crumb, replacement)
                else:
                    root_crumb.unlink()
    except OSError:
        pass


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


def handle(
    event: dict, root: Path, project: str, *, after_output: list[TurnCapture] | None = None,
) -> dict:
    conversation = str(UUID(event["conversationId"]))
    agent = "ag-" + conversation[:8]
    cap = TurnCapture(root, project, agent)
    name = event.get("hookEventName")
    if name not in ("SessionStart", "PreInvocation", "BeforeAgent", "Stop"):
        return {}
    if name == "PreInvocation" and event.get("invocationNum", 0) != 0:
        return {}
    cwd = event.get("cwd") or ""
    workspace = max((p for p in event.get("workspacePaths") or [] if Path(cwd).is_relative_to(p)), key=len, default=cwd)
    kind, parent, by = _helper_signal(event, conversation)
    cap.note_origin("antigravity", conversation, cwd, helper_kind=kind, helper_of=parent, helper_of_by=by)
    is_helper = bool(kind) or cap.is_helper()
    if is_helper:
        # Subagents run inside the parent's agy process: a breadcrumb would
        # compete for parent PID ownership (MCP 409 and delivery unsafe).
        _drop_breadcrumb(root, workspace, conversation)
    if name in ("SessionStart", "PreInvocation", "BeforeAgent"):
        if not is_helper:
            # agy --conversation starts a new process without repeating SessionStart.
            importlib.import_module("claude-code-capture").write_breadcrumb(
                str(root), project, conversation, workspace, tool="antigravity", agent_id=agent)
        if name in ("PreInvocation", "BeforeAgent"):
            unanswered: list[tuple[int, str]] = []
            resolved_str = ""
            if event.get("transcriptPath"):
                resolved = _transcript_path(event, conversation)
                resolved_str = str(resolved)
                if resolved.is_file():
                    unanswered = capture_transcript(
                        cap, resolved, conversation, False, open_incomplete=False, is_helper=is_helper,
                    )
            raw_input = event.get("lastUserInput") if "lastUserInput" in event else event.get("prompt")
            prompt = _unwrap_prompt(str(raw_input or "")).encode("utf-8", "replace").decode("utf-8")
            signals = _pre_turn_signals(
                cap, prompt, root, project, agent,
                unanswered=unanswered, transcript_path=resolved_str,
                is_helper=is_helper, session_ref=conversation,
            )
            notice = format_signals(signals, "antigravity", cap=cap)
            if notice:
                if after_output is not None:
                    after_output.append(cap)
                return {"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}
            return {}
        with cap._meta_lock():
            meta = cap._load_meta()
            if not meta.get("identity_told"):
                meta["identity_told"] = True
                _atomic_write_json(cap.meta_path, meta)
        if is_helper:
            helper_of = parent or str(meta.get("helper_of") or "")
            suffix = f" (helper of {helper_of})" if helper_of else " (helper)"
            notice = f"[slightly-parallel] project {project} · your agent_id is {agent}{suffix}"
        else:
            notice = f"[slightly-parallel] project {project} · your agent_id is {agent}"
        return {"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}
    if event.get("fullyIdle") is False:
        return {}
    resolved = _transcript_path(event, conversation)
    unanswered = capture_transcript(
        cap, resolved, conversation, bool(event.get("continuationActive")),
        open_incomplete=event.get("terminationReason") == "USER_CANCELED",
        is_helper=is_helper,
    )
    if not event.get("continuationActive"):
        with cap._meta_lock():
            meta = cap._load_meta()
            changed = meta.pop("inflight_prompt", None) is not None
            if unanswered and not is_helper:
                new_un = {"path": str(resolved), "pos": unanswered[-1][0]}
                if meta.get("unanswered_pos") != new_un:
                    meta["unanswered_pos"] = new_un
                    changed = True
            elif meta.pop("unanswered_pos", None) is not None:
                changed = True
            if meta.get("capture") == "import" and int(meta.get("live_from") or 0) > int(meta.get("message_count") or 0):
                meta.pop("live_from", None)
                changed = True
            if changed:
                _atomic_write_json(cap.meta_path, meta)
        if not is_helper:
            cap.request_calibration_hint()
        if not is_helper and not (msgs.stop_waiting(root, agent) and terminal_types(str(root), agent, cap.meta_path)):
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
    after_output: list[TurnCapture] = []
    try:
        if not args.data_root.is_dir():
            raise FileNotFoundError("capture data root is unavailable")
        reply = handle(json.load(sys.stdin.buffer), args.data_root, args.project, after_output=after_output)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"[slightly-parallel] Antigravity capture: {exc}", file=sys.stderr)
        if args.data_root.is_dir():
            record_failure(args.data_root, args.project, "?", "antigravity", str(exc))
    print(json.dumps(reply), flush=True)
    for cap in after_output:
        cap.acknowledge_output()


if __name__ == "__main__":
    main()
