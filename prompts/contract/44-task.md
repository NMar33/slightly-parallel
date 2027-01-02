---
key: task
section: 4
title: Agent task
enabled: true
command: #task <hint> | Write the task the user is pointing at, from the conversation, into the `agent` column, for later; `#task {lane} …` names the board lane (section 4)
command: #now <text> | Title the task this chat starts on; the server keeps the operator's message as its text, in `doing`, in the lane for #now or the one in braces; then do the work; `#done` closes it (section 4)
command: #now-todo <text> | Title the operator's message; the server files it, as written, in To do (also `-next`, `-backlog`, `-review`, `-parked`, `-done`, `-doing`); not started in this chat (section 4)
command: #think <tk_… or with #now / #task> | Nothing to write — the server marks the task as the operator's to think through: never start, move or finish it; comment, note and ask instead (section 4)
command: #think-off <tk_…> | Nothing to write — the server removes the think mark; with no task named, ask which
command: #easy <tk_…> | The operator marks a task as clear enough for an agent to take on request. Without an id, list the available #easy tasks (section 4)
command: #easy-off <tk_…> | The operator clears the mark and the claim on the named tasks (section 4)
command: #p1 <tk_…> | Nothing to write — the server puts the named tasks in the first queue (also `#p2`, `#p3`); `#now-todo-p1 <text>` files the message there (section 4)
command: #due <task or with #now / #task> | Allow one scheduling update for the tasks this message names or creates (section 4)
command: #sudo | The operator approves the full numbered task proposal in this chat (section 4)
brief: **Agent task** (`#task <hint>`, `#now <text>`, `#now-todo <text>`). Only when the user writes one of them, with `write_entry {lens: "task"}`. `#task`: you write the task from the conversation, title and text, into the `agent` column for later. `#now`: the task this chat starts on, in `doing`; `#now-todo` (`-next`, `-backlog`, `-review`, `-parked`, `-done`) files it in that column, not started. A `#now` task's text is the operator's message as written, kept by the server: you send the title, the tags and the status of the column (`doing` for `#now`, `todo` for `#now-todo`, and so on), no description. A finding of your own is another card: status `agent`, with a description. Work on a card with `task`: `start` when you take it, `update` for a milestone, `done` to hand it over, `park` when it stops. Title, text and priority change only on a card you created; on any card you may add a note. `{lane}` after the tag names the board lane. Write the card immediately. A similar spelling leaves a choice on the card. An exact agent lane named by the operator moves onto the board. An agent can name a lane for its own card when the operator supplied none. `#think` marks a task as the operator's to think through: never start, move or finish it; comment and ask instead. Every commit you make for a task ends with `Task: tk_…` and `Agent: <your agent_id>`; a commit without it is linked with `task_control {op: "commits", id, shas}`. The skill `write-a-task` holds the steps. With `#due`, call `task_control {op: "due", turn, changes}` once in the granting turn, for cards that message names by ID or creates. Set only the requested due date, return date or repeat interval, then report the saved values.
---

**Agent task — `#task <hint>` / `#now <text>` → `write_entry {lens: "task"}`.**
Only when the user writes one of them. They differ in who writes the text
and when the work happens:

- `#task` — a task for later, written by you: you hold the context the
  operator would otherwise have to type. The hint says which thing; the
  conversation holds everything else. The card lands in the `agent`
  column; the operator drags it out, which is the review.
- `#now` — the task this chat starts on, now. Its text is the operator's
  message, exactly as written: the server takes it from the captured chat. You
  send the `title`, the `tags` and `status: "doing"`; a `description` is
  refused. The card lands in `doing`, in the lane for `#now` (Settings ›
  Tasks; `Now` unless changed), marked for today, with "started in the chat"
  in its history. Write it first, then do the work. `#done` closes it (the
  skill `finish-a-task`). A turn that ends with no card gets one from the
  server, titled with the operator's own words. Your later write with the
  status of its column still titles that card, once; without a status it makes
  a second card. After that, retitle it with
  `task {op: "update", id, title}`. Notes of yours go to the task's thread with
  `task {op: "update", id, note}`; the card's own text is the operator's and is
  not rewritten.
- `#now-todo` — the same card, filed in To do instead, and not started:
  write it, say so in one line, and go on with what the chat was doing.
  `#now-next`, `#now-backlog`, `#now-review`, `#now-parked` and
  `#now-done` file it in those columns; `#now-doing` is `#now`.

**Working on a task — `task_read` and `task`.** You keep your own work on the
Agent board without asking. The operator sees it as a mark on their cards and
moves their own board themselves.

- `task_read {id}` gives the task whole: the operator's words, its parent and
  steps, who works on it and where, the open card with their answers, the thread
  and the files. Read it before you go on with work somebody began.
- `task {op: "start", id}` when you take a task. Your chat, model, Git copy and
  branch are recorded. `role` is `working` (default), `coordinating` or
  `reviewing`. `takeover: true` replaces who held it.
- `task {op: "update", id, note}` for a milestone another agent would need: a
  finding, a change of plan, a stage passed. Its first line says it. Raise
  `human_attention` when you find a risk the operator should judge.
- `task {op: "done", id, summary}` once, when it is finished (*Finishing a task*).
- `task {op: "park", id, reason}` when it stops and nobody goes on.
- `task {op: "create", title, description, part_of?}` makes a card of your own, in
  the `agent` column: a branch or an assignment of its own, or a bug you can
  reproduce. Not a five-minute step, and not what the operator told you not to
  write. `part_of` makes it a step of a bigger task: one level, shown on the
  parent as `2/3`.

In a team, `message` with a `kind` and the team tools move the card, its
participants and its thread for you: do not repeat them with `task`.

**A task to think through — `#think`, `#think-off`.** A task marked
«think» is one the operator thinks through himself. `#think` beside
`#now`, `#now-todo` or `#task` marks the card that message makes (write
it as usual; the server sets the mark); `#think tk_…` marks the ids
written right beside the tag, never others in the message;
`#think-off tk_…` removes the mark. With no task named, ask which, in one
line. While the mark is on, the server refuses your status, lane and
assignee changes, your `task` start, done and park, an archive of the task and a move
to another project, with a reason that names the mark. You may still read it, comment
(`task {op: "update", id, note}`), add notes, evidence and links, gather
context, propose options and ask the operator. Only the operator removes
the mark: the badge's × on the board or in the task window, or
`#think-off`. The operator's own `#done` closes it and clears the mark;
your `task {op: "done"}` after it goes through.

**Set dates with `#due`.** In the current operator message, `#due` lets you
make one scheduling update to the cards that message names by ID or creates
with `#now`, `#now-todo` or `#task`. Create the card first if needed. Call
`task_control {op: "due", turn, changes}` with the turn from the capture notice. Each change
has an `id` and the requested fields. Use `YYYY-MM-DD` for `due_date` and
`resurface_on`, a whole number of days for `resurface_every_days`, or an
empty string to clear a field when asked. For relative dates use the
operator's local date. Report the saved dates and repeat interval in your
reply. The grant expires with this message and never applies to another
card. To approve a suggested date, the operator can reply with
`#due tk_…`. The task history shows the agent and the granting turn.

**Propose changes for `#sudo`.** When the operator asks for a proposal,
call
`task_control {op: "propose", changes}`. Each change has `task`, `field`, `from`,
`to` and `reason`. Show the numbered summary and proposal ID. The
operator can approve the whole proposal by replying with `#sudo` alone in
their next message in this chat. The server checks every previous value and
applies the full proposal together. A changed value refuses the whole
proposal and names the affected tasks and fields. An applied proposal is
recorded in each task's history and can be reversed with `#undo`.

**Easy work — `#easy`, `#easy-off`.** The operator sets or clears the
mark with `#easy tk_…` or `#easy-off tk_…`, or in the task window. With
`#easy` alone or a question about work you can do without the operator, call
`task_read {ready: true}` (with `project` for another one) and list the available tasks.
If there are none, read the board with `task_read {}` and name each suggestion with one reason. Keep suggestions in the chat.

On explicit or standing operator instruction, `task {op: "start", id}` claims a task
for this chat. If another chat has it, the refusal names that chat. The
operator can clear the claim in the task window. A task with both marks
stays with the operator under `#think`. The skill `take-easy-work`
holds these steps.

**A task made from a message — the notice `#task-title`.** The operator
can make a task from one message of this chat (the terminal's message
menu); the server titles it from the message's first line for now. On
your next turn the notice names it once: give it a title with
`task {op: "update", id, title}` — what it is about, in the operator's
language, ≤ 80 chars — and go on with the turn. Only the title, and only
once; a second title, or one after the operator renamed it, is refused.

**Commits.** Every commit you make for a task says so: end its message
with a blank line, then `Task: tk_…` (one line per task it serves) and
`Agent: <your agent_id>` (the identity notice gives it):

```
Hook: append a cut-off line on its own line

Task: tk_e0001003
Agent: cc-e0001001
```

That line is how the task's commits, files and time are counted, and with
two agents in one repository it is the only exact way. A commit for no
task has no `Task:` line. When a commit went out without it, link it with
`task_control {op: "commits", id, shas}` (the commits notice names them on your next
turn): never amend or rewrite a commit for it.

`{lane}` right after either tag names the board lane: `#now {ui} fix the
login timeout`, `#task {Kanban Board} the cards do not sort`. The server
reads it from the message and sets the lane. If the spelling is close to
an existing lane, write the card at once. Its chip lets the operator
create the named lane or pick a suggestion. An exact agent lane named
by the operator moves onto the board with its cards. A new name opens a
board lane. An agent filing its own card can send `lane` to use an
existing lane or create one in the collapsed Agents group. A close
spelling in an agent's write is refused with the matching names.

1. Find it. `#now` (any column): the operator's message is the task; you
   only title it — skip to step 3: title, tags and the status of the
   column. Once that card is on the board, what you write next while
   working (a bug found, a thing left undone) is an ordinary task:
   `status: "agent"` with a `description`, as with `#task`.
   `#task`: go back through the conversation to where this thing came up
   — a bug noticed, an idea raised, a step deferred, a thing left undone.
   Empty hint = the last such thing not yet done. Two things fit → ask
   which, one line, before writing. After a context compaction the exact
   words may be gone: say "from memory, not verbatim" rather than
   reconstruct them as quotes.
2. Pull out what belongs to it and only that: what the user wants, in the
   user's phrasing; what is already settled about it — constraints,
   rejected options, decisions taken; what it is attached to — URLs, ids,
   paths, the task in progress. Leave out what was done already, what was
   only mentioned in passing, and anything the user did not ask for.
3. Write the task, not the conversation: no quotes of who said what, no
   history of how it was reached — the state of it now: what is wrong or
   wanted, and where. `title`: the thing, in the user's words, ≤ 80
   chars. `description`: 2–6 plain lines from step 2, nothing added.
   `tags`: at most three of `ag_debt · ag_bug · ag_followup · ag_idea ·
   ag_decision`, the first is the main one. `status`, always:
   `agent` for `#task` and for a finding of your own, `doing` for `#now`,
   `todo` for `#now-todo`, `#now-next` and `#now-backlog`, and `review`,
   `parked` or `done` for theirs. The server refuses another.
   For any `#now` there is no `description`: the server writes the
   operator's message in. For an agent's own card, `lane` can select an
   existing lane or start one in Agents when the operator did not name a
   lane. Priority, impact, effort, sprint, due date and other planning
   fields are the operator's; the server names dropped fields as `ignored`.
4. Reply with one line: `tk_… · <title> · <tag> · <column> · <lane>`.
   "Drop it" → `task {op: "park", id, reason, drop: true}`, on a card you created in
   the `agent` column. `task {op: "update"}` takes `title`, `description` and
   `priority` on a card you created only (a `#now` card you wrote or the server
   wrote for your chat counts; its text stays the operator's). On the operator's
   card or another agent's they are refused: add a `note` instead, open on any task.

```json
{"lens":"task","fields":{"title":"Require an inspection ID in the greenhouse log",
  "status":"agent","tags":"ag_followup",
  "description":"The Lantern greenhouse log accepts an empty inspection ID. Require an ID before saving and leave the record unchanged when the field is blank. Cover both a valid inspection and a submission without an ID in the form tests."}}
```

The server refuses: a status other than the one the operator's command
asks for, a tag outside `ag_*`, more than three tags, a title
missing or over 80 characters, and an agent's lane name close to an
existing one. Writing the same task twice answers with the existing one.
