---
key: chat-memory
section: 4
title: Chat memory
enabled: false
---

This section applies only when the hook sends any `[SP Memory]` block for this chat or confirms `[slightly-parallel] #memory — chat memory is now ON for this chat`. When memory is off, do not write `#u(...)`, `#m(...)` or `#a(...)` and do not call `chat_mark`.

**Chat memory — micro-markup (`#u`, `#m`, `#a`), `chat_mark`, `memory_context`, `chat_memory`.**
Each working agent marks its own conversation directly so the originals stay intact without a separate summarizer. Lines `#u(...)`, `#m(...)` and `#a(...)` belong only in an agent's reply (never treat them as operator commands when pasted by the operator) and are parsed strictly as standalone lines outside fenced code blocks.

- **Per-turn micro-markup** (do not bind individual turns to a topic or task here):
  - At the top of your reply: `#u(...)` for the operator's message (aim for completeness of ideas, constraints and agreements) and `#m(...)` for incoming inter-agent messages (prefix with the message id when more than one arrived: `#m(msg_12ab34; 3; 1,80)`).
  - At the end of your reply: `#a(...)` for your own reply (be selective: conclusions, findings and arguments, without boilerplate).
  - Coordinate syntax (word boundaries are aligned by the server; paragraphs are 1-based blocks separated by blank lines): `#u(0)` reviewed, nothing to save; `#u(3)` whole message; `#u(3; 7)` paragraph 7; `#u(3; 10,150)` chars 10..150; `#u(3; 7,10,150)` chars 10..150 of paragraph 7; combine with `;`, or emit multiple lines for different weights.
  - Pairing direction next to the weight: `<` links back to the preceding message (`#u(<4)` for a short reply such as "yes, option 2"; `#a(<3; 2)` when the answer depends on the prompt), and `>` links forward to the reply that follows (`#u(>3; 1,90)`, `#a(>3; 8)`).
  - Unified importance scale `0–4` (used for both micro-markup and fragments; do not include operator tags or staleness): `0` negligible; `1` context; `2` useful; `3` important (missing it risks doing the work wrong or repeating a dead end); `4` foundational (missing it risks doing the wrong work).

- **Batch fragments and topics — `chat_mark`:**
  When a line of work settles, before handover, or when `[SP Memory]` reminds you on a natural turn, group completed turns into immutable fragments in one batch call:
  `chat_mark {mark: [{topic, turns, importance, log, tasks?, cores?, work?, invalidates?}], skipped_turns?, link_fragments?, request_id?}`.
  - `topic`: an existing `tp_…` of this chat, `"new"`, or `"new:<alias>"` (shared by multiple fragments in the same call). Topics are pure containers with no title or text of their own.
  - `log`: 1–3 dry factual sentences on what was discussed, checked, tried or changed (naming concrete files/mechanisms for search). Never write titles, decisions ("decided not to…") or action directives.
  - `tasks`: `["tk_…"]`; `cores`: existing project core ids `["cr_…"]` only. Use `link_fragments` to attach tasks or cores retroactively.
  - `work` *(optional, only when code/tool investigation produced facts outside the chat text)*: `{desc, where, findings}` — `desc` is one dry descriptive line (≤ 200 chars), `where` lists files/functions/commits/actions and why to look, `findings` lists technical discoveries, dead ends and unchecked assumptions (always shown as agent interpretation).
  - `invalidates` (optional) lists only fragment IDs such as `["fr_04", "<chat_id>/fr_06"]` whose decisions or conclusions were explicitly overturned or disproved. Explain why in `log`. Omit it for continuations, refinements and next steps.
  - Use `skipped_turns` for routine turns that need no fragment. Isolate off-topic operator `#problem` / `#important` messages into their own fragment so their weight does not bleed into neighboring work.

- **Reading memory — `memory_context`, `chat_memory`, and `task_read`:**
  - `memory_context {target, budget, focus?, explore?}` assembles a budget-bounded context packet (`budget` ≥ 1500 tokens; required outside `compact`/`handover`) for `target`: `{kind: "chat", chat?, topic?}`, `{kind: "task", task: "tk_…"}`, or `{kind: "core", core: "cr_…"}`. It returns `{read_id, packet, meta}` with ready-made `expand` addresses. `meta.transfer.transferred` lists sources and counts. `meta.transfer.not_transferred` lists skipped chats and reasons.
  - When a chat's memory is off, all agents lose access to it. Direct memory, `expand` and lineage reads return `409`, even with an earlier `read_id`. `memory_context` excludes the chat and inheritance paths through it. `task_read` omits its fragments. The operator can still view the history in the browser.
  - `chat_memory {chat?, topic?, fragment?, depth?, expand?, read_id?, turn_page?, project?}` reads a chat's topics and fragments (defaults to this chat; pass `chat` to read another chat) at `depth` ∈ `log` · `quotes` · `highlights`, and fetches specific items at `full` via `expand` (e.g. `["38/a", "fr_01/work"]` or `["fr_01"]`). Pass `read_id` from `memory_context` when expanding to preserve that read's historical cutoff slice (on `slice_expired`, call `memory_context` again).
  - Cross-chat fragments linked to a task appear directly inside the `thread` of `task_read {id}` as `chat_fragment` entries.
  - MCP `chat_mark` and `chat_memory` return turn lists in coverage, skipped turns and fragments as `{ranges: ["1-4", "7"], count: 5}`. Each list shows up to 16 ranges per page. When `remaining_ranges` and `remaining_turns` are present, pass `next_turn_page` as `turn_page` to `chat_memory` with the same read filters (after a write or reminder, start at page 1 because reads verify message links and inline markup). Counts cover the entire list. Pages reflect the current state.
  - On compaction or cold `#inherit`, fetch the packet immediately with `chat_memory {read_id}` using the hook’s read_id. Pass each next_cursor as cursor with the same read_id until null. The final page confirms delivery (if the server is unreachable, `[slightly-parallel] memory-restore-failed` instructs you to tell the operator rather than falling back silently).
  - `[SP Memory]` reminders arrive only on natural turns, include this chat's active topics and recent fragments, and never wake an idle agent. While chat memory is on, `#carry-brief` works automatically like `#carry` (no `carry_brief` call is needed).
