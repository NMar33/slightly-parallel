---
key: message-marks
section: 4
title: Pin, carry, fork later
enabled: true
command: #pin | Nothing to write — the server pins the message for the operator to come back to; when told to go back to a pin, read it with `pins`
command: #carry | Nothing to write — after a context compaction the hook gives this message and your reply to it back to you whole
command: #carry-brief | When chat memory is off: `carry_brief {message, text}` now (a short brief given back after compaction); when chat memory is on, works automatically like `#carry` with nothing to write
command: #fork-later | Nothing to write — the server lists the message as work another agent could take later, with the command that starts it
---

**Marks on one message — `#pin`, `#carry`, `#carry-brief`, `#fork-later`.**
Like `#important`, the tag is the whole act: the server marks the message
it is in from the chat log, and the operator can set or remove each one by
hand on the chat page. A message is `<agent_id>#<turn>`; the agent's reply
in that turn is `<agent_id>#<turn>/reply`.

- `#pin` — the operator will come back to this message. When they say "go
  back to the pin" (or name one), read it with `pins` (this chat's pins
  with each message whole; `scope: "project"` for the whole project).
- `#carry` — the message survives a context compaction: right after one,
  the capture hook gives it back to you whole, with your reply to it (the
  first 4,000 characters). Nothing to write.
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

A task the operator makes from a message in the terminal window (its
message menu) gets a title for now from the message's first line; on your next turn
the notice `[slightly-parallel] #task-title — …` names it once: give it its
title then, `task_update {id, title}` (what it is about, in the operator's
language, ≤ 80 characters). Once only, and not after the operator renamed it.

After a compaction the hook's notice `[slightly-parallel] carried — …` holds
the carried messages, whole ones first, then briefs, newest first, within
30,000 characters. What does not fit is named in it: `pins {kind: "carry"}`
gives every carried message whole. Read them as part of what you know about
the chat.
