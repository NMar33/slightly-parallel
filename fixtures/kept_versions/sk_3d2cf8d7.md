---
id: sk_3d2cf8d7
kind: skill
---

## Version 1 · 2611-29 13:02 · edited
> Built into Slightly Parallel

---
name: take-easy-work
description: "Find and claim tasks the operator marked #easy. Use when the operator asks what work can proceed without them or asks an agent to take easy work."
---

Run `easy_tasks {}` for this chat's home project. For a project the operator
names, use `easy_tasks {project}`. List the available tasks in the chat. If none
are marked, read the board with `tasks {}` or `tasks {project}` and give one
reason per suggested task.

The operator sets and clears the mark in the task window. Keep suggestions
in chat.

Claim the named task with `easy_take {id}` when the operator tells you to take
it, including under a standing instruction to do easy work. If another chat
holds the claim, say who has it. An operator can clear the claim from the
task window. When `#think` is also present, the task stays with the operator.

## Version 2 · 2611-29 15:38 · edited
> Built into Slightly Parallel

---
name: take-easy-work
description: "Find and claim tasks the operator marked #easy. Use when the operator types #easy, asks what work can proceed without them, or asks an agent to take easy work."
---

Run `easy_tasks {}` for this chat's home project. For a project the operator
names, use `easy_tasks {project}`. List the available tasks in the chat. If none
are marked, read the board with `tasks {}` or `tasks {project}` and give one
reason per suggested task.

The operator sets and clears the mark with `#easy tk_…` and `#easy-off tk_…`
or the task window. Keep suggestions in chat.

Claim the named task with `easy_take {id}` when the operator tells you to take
it, including under a standing instruction to do easy work. If another chat
holds the claim, say who has it. An operator can clear the claim from the
task window. When `#think` is also present, the task stays with the operator.

## Version 3 · 2701-03 02:23 · edited
> Built into Slightly Parallel

---
name: take-easy-work
description: "Find and claim tasks the operator marked #easy. Use when the operator types #easy, asks what work can proceed without them, or asks an agent to take easy work."
---

Run `task_read {ready: true}` for this chat's home project. For a project the
operator names, add `project`. Those with `easy: true` are the operator's; the
others are cards agents wrote. List the available tasks in the chat. If none
are there, read the board with `task_read {}` and give one reason per
suggested task.

The operator sets and clears the mark with `#easy tk_…` and `#easy-off tk_…`
or the task window. Keep suggestions in chat.

Claim the named task with `task {op: "start", id}` when the operator tells you to take
it, including under a standing instruction to do easy work. If another chat
holds the claim, say who has it. An operator can clear the claim from the
task window. The answer is the task whole: read it, then work. When `#think` is also present, the task stays with the operator.
