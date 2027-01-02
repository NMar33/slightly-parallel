---
key: message-marks
section: 4
title: Pin, carry, fork later
enabled: true
command: #pin | Nothing to write — the server pins the message for the operator to come back to; when told to go back to a pin, read it with `pins`
command: #carry | Nothing to write — when chat memory is off, after a context compaction the hook gives this message and your reply to it back whole; when chat memory is on, it raises the message's memory weight across compactions
command: #carry-brief | When chat memory is off: `carry_brief {message, text}` now (a short brief given back after compaction); when chat memory is on, works automatically like `#carry` with nothing to write
command: #fork-later | Nothing to write — the server lists the message as work another agent could take later, with the command that starts it
command: #memory | Nothing to write — the hook turns on memory for this chat
command: #memory-off | Nothing to write — the hook turns off memory for this chat
command: #inherit <agent_id[:turn]> | Nothing to write — the hook links the named parent chat(s) into this chat's `inherited_from` lineage (and injects handover memory when chat memory is on in a cold chat)
command: #inherit-off <optional agent_id> | Nothing to write — the hook removes the named parent (or clears `inherited_from`) and suppresses automatic fork linking
---

**Marks on one message — `#pin`, `#carry`, `#carry-brief`, `#fork-later`, and chat inheritance `#inherit`.**
Like `#important`, the tag is the whole act: the server marks the message
it is in from the chat log, and the operator can set or remove each one by
hand on the chat page. A message is `<agent_id>#<turn>`; the agent's reply
in that turn is `<agent_id>#<turn>/reply`.

- `#pin` — the operator will come back to this message. When they say "go
  back to the pin" (or name one), read it with `pins` (this chat's pins
  with each message whole; `scope: "project"` for the whole project).
- `#carry` — when chat memory is off, the message survives a context
  compaction: right after one, the capture hook gives it back to you whole,
  with your reply to it (the first 4,000 characters). When chat memory is
  on, compaction restores context through `memory_context` and `#carry`
  sets a minimum weight of 5 for the target chat. In task and core
  contexts it adds 1 to the weight. There is no separate `carried` dump. Nothing to write.
- `#carry-brief` — when chat memory is off, the message survives as a
  brief you write now: `carry_brief {message, text}` (`message` as the
  notice names it, in the form `<agent_id>#<turn>` or
  `<agent_id>#<turn>/reply`). The brief is what the message says and the
  context needed to understand it after the chat is compacted: who asked,
  what for, what was decided — a few sentences, at most 4,000 characters.
  When the operator marks a message this way by hand while chat memory is
  off, the next notice names it: write its brief then. When chat memory is
  on for this chat, no `carry_brief` call is needed: `#carry-brief` works
  automatically like `#carry`.
- `#fork-later` — work another agent could take later, in parallel. Go on
  with the message as usual; the operator starts the fork from the list.
- `#inherit <agent_id[:turn]>` / `#inherit-off [<agent_id>]` — links one or
  more parent chats (at an explicit turn cutoff or their latest completed
  turn) into this chat's `inherited_from` lineage, or removes them. The
  hook writes `lineage.json` and confirms in one line; nothing to write.

A task the operator makes from a message in the terminal window (its
message menu) gets a title for now from the message's first line; on your next turn
the notice `[slightly-parallel] #task-title — …` names it once: give it its
title then, `task {op: "update", id, title}` (what it is about, in the operator's
language, ≤ 80 characters). Once only, and not after the operator renamed it.

When chat memory is off, after a compaction the hook's notice
`[slightly-parallel] carried — …` holds the carried messages, whole ones
first, then briefs, newest first, within 30,000 characters (what does not
fit is named in it: `pins {kind: "carry"}` gives every carried message
whole). When chat memory is on, compaction injects a `memory_context`
packet instead (with its `[SP read_id: mr_…]` for `chat_memory` expansion;
if the server cannot assemble it, `[slightly-parallel] memory-restore-failed`
tells you to alert the operator rather than proceeding on incomplete memory).
