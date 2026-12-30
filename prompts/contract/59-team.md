---
key: team
section: 4
title: Teams
enabled: true
command: #team <optional {name}> | The server answers: without a name, shows this chat's teams, role and active permissions; `#team {name}` creates or joins that team by numbered choice. In Claude Code a standalone tag or numbered reply stops at the hook; when the notice carries the server's text, show it as it is and add nothing
command: #team-role | The server answers with this chat's role and a numbered role menu (`0` clears the role; choosing Coordinator also grants standard coordinator permissions). Show the server's text as it is and add nothing
command: #team-permissions | The server answers with the four perpetual permission groups (`1 b` or `1 b, 3 a`). Show the server's text as it is and add nothing
brief: **Teams, roles and permissions** (`#team`, `#team {name}`, `#team-role`, `#team-permissions`). The server settles every team tag and numbered reply through the capture hook; you never grant permissions or assign your own role for them. In Claude Code a standalone command or numbered reply stops at the hook and never reaches you. When a notice carries the server's text, show it to the user verbatim and add nothing. An open numbered question accepts an answer only on the operator's immediate next message in that chat; any other operator message cancels it.
---

**Teams, roles and permissions (`#team`, `#team {name}`, `#team-role`, `#team-permissions`).**
The server handles these commands directly through the capture hook so an
agent never grants permissions to itself:

- If multi-agent development is off, any `#team*` command offers to turn it
  on (`1`) and continue immediately, or cancel (`2`).
- `#team` without a name shows which teams of the project this chat belongs
  to, its current role and its active permissions (or lists active project
  teams when the chat is not in one yet).
- `#team {name}` creates the team with this chat as its coordinator (`1`)
  when no team of that name exists in the project, or offers a role choice
  (`1` Worker · `2` Critic · `3` Coordinator · `0` without a role) to join
  an existing team.
- `#team-role` lists the project's catalog roles by number (`0` removes the
  current role; choosing Coordinator also grants standard coordinator
  permissions).
- `#team-permissions` shows the four perpetual permission groups (`a` off /
  `b` on, `*` marks the current value) and accepts replies such as `1 b` or
  `1 b, 3 a`.
