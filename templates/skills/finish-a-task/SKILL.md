---
name: finish-a-task
description: "Report what the operator's #done closed, show doubtful tasks with the supplied confirmation line, and add a report and evidence to each task that moved. Use when the [slightly-parallel] #done notice appears."
---

`#done` is the operator's verdict. The server has already applied it: you
never change a task's status. Your part is the account.

1. Call `task_control {op: "after_done"}`. It answers `tasks` (each: `id`, `title`, `result`,
   `stretch` with `start`, `end`, `turns`, `minutes`), `doubt` when IDs
   need confirmation, and `confirmation` with the ready command.
   - For each doubtful ID, show its reason. Give the ready line verbatim
     for the operator to copy and send. A plain yes has no effect.
   - With `unnamed` and no doubtful IDs, ask which task is done. The
     operator answers with `#done tk_…`.
   - `result: already` or `archived`: say so in one line; nothing moved.
2. Say in one line what moved: `tk_… "title" moved to done — turns
   12–31, 1h 20m.`
3. For each moved task, `task {op: "done", id, summary}`: one line, what
   shipped, as a fact about the product. It moves nothing on a done task;
   it is the note on the card.
4. When `evidence` is true for a task, the report's answer carries the
   operator's instructions: follow them (the skill `task-evidence`).
5. When the answer names a task's topic (an entry point), add one
   message of where it stopped: `entrypoint_stop {id, task_id, text}`,
   one or two plain sentences — what is done, what is not, what waits for
   whom. One per topic, even when two of its tasks closed. A task with no
   topic: if its work belongs to an entry point of this project, set it
   with `task_control {op: "topic", id, topic}` first. A way in only when you made one or its way to
   open changed (`entrypoint_way`, a shot while it is up); a new entry
   point only by section 4's rule (`entrypoint_offer` first).
6. If choices were made in the stretch that are not logged yet, offer
   `#decision` in one line.
7. Next tasks, only when a step follows without which the task does not
   do what it was for (section 4's examples): call
   `task_control {op: "after_done", proposals}` (at most three `{title, line}`), drop one whose `similar`
   task is the same thing (call again with the rest), and end the reply
   with the answer's `show` line as it is. More than three: say the task
   is not finished instead. None: offer nothing. When the operator
   answers, `task_control {op: "after_done", numbers}` with the numbers they wrote. Then go
   on with the operator's next request.

{{part:done}}
