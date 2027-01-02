# Slightly Parallel API reference

Every route the server publishes, once each, grouped by area and in route
order inside the area. Interactive OpenAPI docs are at
`http://localhost:8123/docs`; this page lists them.

Each line reads: **method · path — what it does. Body: … Answers: …**
"Body" lists the JSON keys a `POST` reads; "Answers" the top-level keys of
the 200/201 payload. `—` means none beyond the lens shape.

## How the API works

- **Dates** use `YYMM-DD`: `2608-12` = 2026-08-12. Times are `HH:MM`, local.
- **ETags** — every list and detail 200 carries an `ETag`; send
  `If-None-Match` and get `304` while nothing changed.
- **Missing data** — missing files and unknown projects answer with empty
  payloads. A CSV that cannot be read is served as an empty list, shows up in `GET /api/health` as `degraded: true` with `load_errors`,
  and the server keeps serving. Any unhandled error answers with an
  `error_id` that matches the traceback in the server log.
- **The repeat rule** — a create mints a deterministic id from
  `(created_date, created_time, project, agent_id, headline)`. Posting the
  same payload again writes nothing and answers `200` with `existing: true`;
  something written answers `201`. This holds on every create route: the
  lenses, scans, the architecture form, task evidence, story notes and tasks.
  On a generic lens create and the architecture form, a post that mints an
  id already written but says otherwise is refused with `409`, naming the
  fields; stamps (who, when, session) are not compared, and a lens compares
  only the fields sent with a value, the form every change field as sent.
  One named exception: `prompt_run` text is not compared (its row keeps no
  `md_ref`), so a same-id prompt run answers `200` existing whatever its
  text. A `project`, when sent, must be a JSON string that names a project
  folder once trimmed, and is stored trimmed; anything else (a number, a
  boolean, null, a list, an object, a blank or unknown code) is `422` with
  nothing written. A create without `project` goes on as before.
- **Retry IDs** — the optional top-level `request_id` identifies one
  intended lens or task create, message, note write, map write, task
  report or task comment. Keep it when retrying after a lost reply.
  Reuse with changed content returns 409. A replay returns the stored
  ID or version and says it already exists. Use a fresh ID for a
  separate intended write. The ID is scoped to the recorded writer
  and the resource or ledger that stores the write. When the schema
  advertises `automatic_retry_keys`, the MCP bridge supplies an ID
  for an unkeyed write and keeps the route's existing deduplication.
  An explicit fresh ID identifies a separate write where the route
  allows one. If the transport loses the reply, the bridge gives
  the caller the ID and remembers it for the same request from an
  identified chat while that bridge is running. Pass the reported
  ID explicitly after a bridge restart or when the chat identity
  is ambiguous. The first keyed standup fixes its covered day even
  if the caller relies on the date default.
- **Named fields** — an entry is written by what it holds, not by slot
  numbers. Each lens has its own names (`backend/backend/entry_fields.py`):
  a decision has `decision`, `why`, `alternatives`, `excerpt`; a problem has
  `problem`, `impact`, `attempts`, `excerpt`; a scan has `summary`, `why`,
  `deltas`, `proof`; a lens with nothing of its own has `headline`,
  `summary`, `points`, `detail`. Creates and updates take these names next
  to the lens's columns. `GET /api/schema` lists them per lens.
- **Row and text** — each entry is a CSV row plus an optional Markdown
  document named by `md_ref`, whose text sits in three sections. The slots
  `l1…l4` are storage only; the server maps each name onto its slot and no
  agent-facing text names them. The MCP translator refuses the slots: an
  agent writes by name or not at all.
- **Entry warnings** — a create that falls short still persists, and the
  answer carries a `warnings` list. Checked today: decisions (rejected
  `alternatives`, the reversal condition in `why`), problems (`impact`,
  `attempts`), rules (the incident behind the rule).
- **Refused writes** — a value that would make a row silently invisible is
  refused with 422 and the allowed list: `sprint.status`, `task.status`,
  `problem.status`. A decision or goal with no first line is refused the
  same way; the requirement is derived from the read models, so the two
  sides cannot drift.
- **Every reason at once** — a refusal whose checks do not depend on each
  other names all of them (`backend/backend/refusals.py`): `detail` is
  text, one line per reason (`reason — what to do`), most general first,
  and the status is the first reason's; one reason reads as it always has.
  The answer adds `reasons`, one `{reason, instead, code, field?}` each; the
  MCP translator numbers two or more. A missing entity (404) and no access
  (403) are each the only reason: the other checks are not run.
- **Agents write through MCP** — a POST whose `actor` or `agent_id` names an
  agent is accepted only with the header `X-SP-Via: mcp`, which the MCP
  translator sets on every call; otherwise 422, naming the tools. The
  operator's pages send a house actor and pass. Setting `agents.mcp_only`
  turns the gate off.
- **Identity in an agent's body** — on every path the MCP writes to (the
  lens creates and updates and `server._MCP_WRITE_PATHS`), an agent's body
  names who it is by `agent_id` or `actor` and nothing else of identity.
  `from`, `from_agent`, `agent`, `created_by`, `session`, `session_id`,
  `created_date` and `created_time` are refused with 422 «`session_id` is
  stamped by Slightly Parallel; leave it out»; a lens create's own
  `created_date`/`created_time` are the exception (the translator stamps
  them there). The same names, or a `project`, inside an object the body
  carries (an evidence item, a map row, a way in) are refused with 422 and
  where they were: «… (inside items[0])». `actor` and `agent_id` naming two
  different agents is 422. Other routes keep their own rules. A writer
  Slightly Parallel has no chat of is refused with 403 on every agent write
  («agent cc-… is not a chat Slightly Parallel has recorded; nothing was
  written. Tell the operator»). With `agents.mcp_only` off these checks
  still hold.

---

## Reading

Derived and aggregate reads. Nothing here appends to a ledger except the two
noted writes.

- `GET /api/health` — liveness plus data-root diagnostics (`degraded`,
  `load_errors`).
- `GET /api/snapshot` — the Overview payload: KPIs, per-project summaries
  with task counts, recent chats and decisions, open tasks in play, every agent.
  Helper chats (a `codex exec`, a `claude -p`, an `opencode run` another chat
  started; `helper` in their `meta.json`) are
  left out of the agents, the counts, the hours and the recent chats here, in
  `GET /api/project/{code}` and in `GET /api/timeline`; search answers no
  helper as an agent (its turns are still found).
- `GET /api/search?q=&types=&limit=` — one word over everything
  (`searchlib.py`): every entity in the registry, every scan, every agent,
  every row of a project's map, and every captured **turn** of every chat —
  a turn at a time, not the transcript as one blob. Each row is matched on its id,
  its own words and its detail document; a turn is matched on what was said,
  never on its chat's name, which every turn of that chat shares. `types`
  names the kinds to look in, singular or plural; empty means all. Answers
  `hits` — `{kind, id, title, project, date, snippet, where, count}`, and for
  a turn also `{role, turn, at, session_id, agent_id}` — title matches first
  and newest first inside that, with `counts` per kind and `total` over every
  match, not the returned page. The index is held in memory and rebuilt when the
  store or a chat changes.
- `GET /api/search/overview?q=&types=` — what is in the index, for a search
  page that has no query yet: the kinds, every day with how much landed on
  it, how long a turn runs (buckets), the chats that carry the weight, who
  said more, and the words that come up most with stop words dropped. It is
  counted once when the index is built, so the page costs a lookup. With
  `q`, the same shape over the rows that match, plus `near`: the words that
  keep this one company, ranked by how much more often they sit beside it
  than they do anywhere else.
- The index is rebuilt when the store or a chat changes, but not more often
  than every 15 seconds: the chat being typed into moves its file on every
  turn, and rebuilding per request cost half a second each.
- `GET /api/timeline?project=&from=&to=` — per-agent activity lanes.
- `GET /api/heatmap?project=` — file × date touch counts from agent metadata.
- `GET /api/timelapse?project=` — one project's whole life as film source:
  cards, moves, the activity chart's series, marks.
- `GET /api/project/{code}` — one project's bundle: summary with task counts,
  decisions, activity, agents.
- `GET /api/projects/{code}/reason` — the operator's one-line note on why
  the project matters. Answers: `project`, `kind` (attention · money · time ·
  learning · other), `text`, `updated_at`.
- `POST /api/projects/{code}/reason` — write it. Body: `kind`, `text`.
  Answers: `project`.
- `GET /api/agent/{agent_id}` — one agent: meta, chat availability, its
  decisions. Agents carry `tool`, `session_ref`, `cwd` — the origin the
  capture hooks record from the first turn, enough to print a resume command.
  Answers: `agent`, `chat_lines`, `chat_available`, `decisions`.
- `GET /api/agents/ping-status` — keep-alive status keyed by agent ID; an
  omitted agent is off. Each value has `state` (`eligible`, `scheduled`,
  `quiet_hours`, `waiting_idle`, `waiting_input`, `waiting_draft`,
  `unavailable` or `unknown`) and `next_at` (ISO time with offset or null).
  `waiting_draft` includes the `terminal_id` and `waiting_since` (ISO time of
  the first observed draft hold on this ping). The terminal tab and agent card
  show the wait and its age. The sender retries on its regular schedule and
  leaves the draft intact.
- `GET /api/agents/groups?project=` — the groups in use, with their members.
- `GET /api/agents/links?project=` — the hand-drawn links between agent lanes.
- `POST /api/agents/links` — draw one. Body: `from`, `to`, `kind`, `style?`,
  `note?`, `from_at?`, `to_at?`, `actor?`. Directed: *from* is the earlier
  lane. Idempotent on `(from, to, kind)`. Answers: `created`, `link`.
- `POST /api/agents/links/{link_id}/update` — body: `kind`, `style`, `note`;
  the ends stay. Answers: `link`.
- `POST /api/agents/links/{link_id}/delete` — answers: `deleted`.
- `GET /api/agents/profiles?project=` — every agent of a project with its
  profile: the roster in one read. Helper chats are not in `profiles`: each
  is in its parent's `helpers`, and `orphans` lists the project's helpers
  whose parent is not known or was not recorded. A helper row:
  `{agent_id, agent_name, chat_title, project, tool, helper_kind, helper_of,
  helper_of_by, started, first_line, message_count, tokens, cost_usd}` —
  `tokens` new input plus output, helpers included; `cost_usd` dollars at
  API prices, null when nothing was priced.
- `GET /api/agents/{agent_id}/profile` — everything one agent left behind,
  `helpers` (the runs it started) included. A helper's own profile carries
  `helper`, `helper_kind` and `helper_of` in `agent`.
- `GET /api/agents/{agent_id}/membership` — the agent's projects:
  `origin` (the project of the folder its chat started in),
  `home`, `members` (origin first), `joined`, `projects` (the same as a comma
  string, the shape tasks carry), `level` 1–3 with `level_words`,
  `runs_from_folder`, `helper`, and `summary`, the operator summary in three
  lines. Folded from `agent_memberships.csv` per request.
- `POST /api/agents/{agent_id}/membership` — the operator's only. Body:
  `op` (`join` | `leave` | `level`; `home` is refused until routing and
  accounting follow it), `project` (join, leave), `value` (level: 1, 2 or 3;
  otherwise an optional one-line reason). Refused, each in one line and
  writing nothing: an agent's identity, a project that does not exist, a
  join of a project the agent is in, a leave of its origin or home or of a
  project it is not in, a helper chat, the values the project delete and the
  chat move write (`project deleted`, `moved from …`), `op: moved`, a field
  of the wrong shape (422 naming it). 503 while a delete or a move holds the
  ledger. Answers: the GET's fields and `row`, the row written.
  A leave and an agent's write that race: a write whose membership check
  starts after the `leave` row is in the ledger is refused; one checked while
  the agent was still a member counts, even when it lands after the leave
  (tests/test_membership_race.py).
- `POST /api/agents/{agent_id}/move-chat` — the operator's only. Body: `to`,
  one of the agent's member projects other than its origin. Moves the chat
  folder there (copy, verify bytes, sha256 and turns, set `project` in the
  copy's meta.json, rename; the original to `.trash/move-<id>-<stamp>/`) and
  writes a `moved` row. Refused in one line, writing nothing: a target that
  is not a member project or is the origin, a folder already at the target,
  a running agent (a turn open, a change in the last 60 s, a lock a hook
  holds), a chat that changed during the copy, a helper chat, two chat
  folders. Answers: `agent_id`, `from`, `to`, `folder`, `trash`, `turns`,
  `files`, `row`, and `effects` — its past minutes, tokens and commit
  ownership count to `to`; its session ids change. A move that stopped
  before the original went to the trash leaves two folders: a second try is
  refused saying which holds the later writes and what to do.
- `POST /api/agents/{agent_id}/move-chat/abandon` — the operator's only.
  Body: `to`, the project that holds the copy a stopped move left. Moves the
  copy (and a `.incoming-<id>` one) to `.trash/abandon-<id>-<stamp>/` by one
  rename, so the move can be made again. Refused in one line, writing
  nothing: `to` not a project code, no copy at `to`, the copy being the
  chat's only folder, two originals, a copy holding writes the original
  lacks, a lock a hook holds in the copy. Answers: `agent_id`, `to`,
  `original`, `trash`, `removed`.
- `GET /api/project-aliases` — the short names the operator's braces may
  name a project by (`#task {SP} …`). Answers: `aliases`, each `{alias,
  project}`. Read from `project_aliases.csv` (`id, at, project, alias, op,
  actor`), append-only, folded by `membership_fold.aliases`.
- `POST /api/projects/{code}/aliases` — the operator's only. Body: `op`
  (`add` or `remove`), `alias` (1–40 letters, digits, `.`, `-`, `_`). An
  alias is unique, any case, across every project code and every alias;
  the check and the write are one step under the file's lock. Refused in one
  line, writing nothing: no such project (404), a name taken (409), not an
  alias of this project on remove (409), a bad name (422). Answers:
  `aliases`, `row`. The settings page for them comes later (step 7).

The braces after `#task` / `#now` (any number, any order, each at most 80
characters: `#now-todo {ui} {writing-tracker} …`) are read by one rule in the
hook and the server (`hookshared.resolve_braces`): `{project:x}` /
`{lane:x}`; an exact project code or alias, any case (a project the chat is
not a member of is refused); an exact live lane of the target board; a near
miss of a code or alias (difflib ratio ≥ 0.8) refused with a hint; anything
else a new lane. Two projects or two lanes are refused and no card is made.
Every refusal of the braces is named at once (`reasons`; the hook's notice
joins them with "; "), except a project the chat is not a member of, which
is said alone. A lane name close to an existing lane files the card in the
default lane with its proposed name and suggestions. A bare name that is
both a project and a lane still asks which after filing. A new lane named
by the operator opens on the board. An exact match to an agent lane promotes it. An agent's create on that command must send the project
the braces named; its status, text, lane, title and tags are then checked
together, every refusal in one answer.
- `POST /api/agents/{agent_id}/group` — body: `group` (empty removes).
  Answers: `agent_id`, `agent_group`.
- `POST /api/agents/{agent_id}/rename` — body: `name`, stored as
  `agent_name` in the agent's `meta.json`. Answers: `agent_id`, `agent_name`.
  Both of these are presentation only; the ids never change.
- `GET /api/chat/{agent_id}?range=a-b` — a raw `chat.md` line slice.
- `GET /api/chats/{agent_id}/memory?project=&depth=&topic=&fragment=&expand=&read_id=&caller_chat=&include_markup=` —
  the chat's memory views (`log`, `quotes`, `highlights`), 3-level `state`
  (`state`, `enabled`, `source`, `chat_mode`, `project_mode`, `global_enabled`, `project`),
  turn coverage, and selectively `expanded` full items (`38/u`, `38/a`,
  `38/m:msg_…`, `fr_01/work`, `fr_01`), plus `markup_by_turn` when
  `include_markup=1`. When `read_id` (`mr_…`) is given, `caller_chat` must match
  the `read_id` owner (`403` otherwise) and turns/fragments are bound to that
  read's historical cutoff slice (`409` `slice_expired` or `422`
  `slice_out_of_bounds`). With `state="off"`, agent reads including `expand`
  return `409` even with a prior `read_id`. The operator can still view the
  history in the browser. This read writes nothing to disk.
- `POST /api/chats/{agent_id}/memory/context` — assemble a budget-bounded memory
  context packet (`>= 1500` tokens; MCP `memory_context {target, budget?, focus?, explore?, entry_mode?, project?}`
  and `X-SP-Stop-Proof`-authenticated compaction/handover hooks) for a chat (with inherited
  lineage), a task (`tk_…`), or a core (`cr_…`). Answers `{read_id, packet, meta}`,
  keeping the dynamic `read_id` outside the start of `packet` for KV-cache
  stability. Disabled chats and inheritance paths through them are excluded.
  A disabled caller or an explicitly requested disabled chat returns `409`.
  `meta.transfer.transferred` lists sources and counts. `meta.transfer.not_transferred`
  lists skipped chats and reasons. The server records operational zero-text telemetry
  plus an optional textless `.json.gz` Offline Replay snapshot under
  `projects/<project>/memory/` when chat memory and telemetry are enabled.
  Hooks with a delivery key receive only the read ID and metadata. MCP `chat_memory {read_id, cursor?}`
  posts to the same context route to retrieve immutable pages of at most 10,000 UTF-8 bytes after JSON string escaping. Only the last page confirms delivery.
  In the chat's `memory/pending_restore.json`, a pending entry may cache `read_id` (the packet ID)
  and `refresh_at` (Unix seconds when the hook should revalidate the link). Older entries
  without these fields request a fresh link on retry.
  Claude hooks keep a separate `compact_scan` in chat `meta.json` (session, file identity,
  offset of the next complete JSONL record, suffix digest and latest boundary). Stop pairs
  `carry_compacts` timestamps with the last ten boundary keys in `compact_keys`.
  A pending Claude turn retains its own `pending_claude_pos` for reply recovery across compactions.
  These fields do not advance the usage cursor. On a cold start the hook checks the last
  512 KiB even when legacy metadata contains a Stop offset. The optional `turn_index`
  in `memory/reminder_state.json` uses `format: 1`. A missing or incompatible version
  triggers a rebuild from the chat. The index holds file checkpoints,
  turn numbers, dialogue lengths and tag exclusions. It contains no messages. Stop builds
  the initial index for large existing chats. The next prompt can then resume reminders.
  The server retains up to 64 packets for 15 minutes. Pending hooks retry after restart or expiry.
- `POST /api/chats/{agent_id}/memory/ack` — capture-hook telemetry endpoint
  authenticated exclusively with the chat's `X-SP-Stop-Proof` header (`403`
  otherwise). Rejects premature delivery acknowledgements and records `Stop` raw `chat.md` bypass or operator `#problem` observations.
- `POST /api/chats/{agent_id}/memory/observe` — MCP translator telemetry sidecar
  recording `chat_memory(expand=…)` expansions and MCP read-tool bypasses
  (`raw_chat_memory`, `task_thread_detail`, `mcp_search`) while keeping all HTTP
  `GET` routes strictly zero-write.

- `POST /api/chats/{agent_id}/memory/mark` — agent batch session write (MCP
  `chat_mark {mark?, skipped_turns?, link_fragments?, project?, request_id?}`):
  groups turns into topics (`tp_…`) and fragments (`fr_…`) with factual `log`,
  `importance` (`0..4`), `tasks`, validated project `cores`,
  optional technical `work` (`{desc, where?, findings?}`), and optional
  `invalidates` (bare list of fragment IDs explicitly overturned, validated by
  scope guard and frozen per scope), records `skipped_turns`, or attaches
  `tasks` and `cores` to existing fragments via `link_fragments`. Refused with
  `409` when chat memory is disabled or its state is `unknown`.
  MCP `chat_mark` and `chat_memory` return turn lists in coverage, skipped turns and fragments as `{ranges: ["1-4", "7"], count: 5}`. Each list shows up to 16 ranges per page. When `remaining_ranges` and `remaining_turns` are present, pass `next_turn_page` as `turn_page` to `chat_memory` with the same read filters (after a write or reminder, start at page 1 because reads verify message links and inline markup). Counts cover the entire list. Pages reflect the current state. HTTP turn arrays remain unchanged.
- `POST /api/chats/{agent_id}/memory/mode` — the operator's only. Body:
  `enabled` (`true`, `false`, or `null` to follow the project again) and
  optional `project`. Updates `settings.json["chats"][agent_id]["memory"]` and
  answers the resolved `state`.
- `PATCH /api/chats/{agent_id}/memory/fragments/{fragment_id}?project=` — the
  operator's only. Body: any of `turns`, `weight_override` (`0..6` or `null`;
  legacy `importance` maps onto `weight_override` while preserving raw agent
  `importance`), `tasks`, `cores`, `revoked_invalidations`. Updates the fragment
  (and keeps its topic's `tasks`/`cores` union in sync).
- `GET /api/chats/{agent_id}/memory/lineage?project=` — the chat's inheritance
  lineage (`snapshot_id`, `inherited_from`, `suppressed_auto_forks`) and resolved
  `effective_cutoffs`. Agent requests for a disabled chat return `409`.
  Agent views omit disabled branches. The operator retains the full lineage
  in the browser. This read writes nothing to disk.
- `PATCH /api/chats/{agent_id}/memory/lineage?project=` — the operator's only.
  Body: `inherited_from` (list of `{chat, up_to_turn?}`). Validates the DAG and
  project boundaries under `.lineage.lock`, freezes `frozen_edges`, and answers
  the updated lineage and `effective_cutoffs`.
- `GET /api/projects/memory` — every known project's chat memory choice (`own`,
  `mode`, `enabled`, `source`) alongside `global_enabled`. Pure read.
- `GET /api/projects/{project}/memory` — one project's chat memory choice and
  resolved `enabled` / `source`. Pure read.
- `POST /api/projects/{project}/memory` — the operator's only. Body: `enabled`
  (`true`, `false`, or `null` to follow the general setting again). Updates
  `settings.json["projects"][project]["memory"]`.
- `GET /api/sessions?project=` — the chats, newest first. Helper chats are
  left out unless `agent_id` names one or `helpers=1`. Each row carries `chat_end_line`, the chat's last line in chat.md, which grows with every captured line (a page's cue to fetch that chat's turns again). Read from the
  captured turns; agents never write these. The pages call them chats; the
  route keeps the name it was published under, and one chat with a long
  pause in it is read as two.
  Each row carries `produced` — every kind an agent can write during the
  run, all twelve of them, counted by agent, day and the chat's own time
  window (`produced.py`) — and `marks`: the saved prompt the chat was sent
  from, and the messages kept out of it by kind (`kept-vision`, `kept-skill`,
  …). Both are read once per store version.
  The session's `git` totals are omitted when its repository history
  could not be confirmed. The response then uses `Cache-Control: no-store`
  and has no ETag, so a later request can show the recovered totals.
  When an incomplete response overlaps startup discovery or a queued or
  running Git read for the repository, it carries `git_pending: true`.
  The Chats page refreshes while the server sends that signal.
- `GET /api/sessions/turns?ids=a,b,c` — the turns of many chats in one
  round trip, up to 500. Answers: `turns`. In a turn's
  `work.uncommitted.paths` a folder git has nothing of is one row whose
  `n` is its number of files; the files the turn touched have their own.
- `GET /api/sessions/{session_id}` — one chat: turn summaries plus a raw
  excerpt.
- `GET /api/sessions/{session_id}/diff?…` — the change behind a work line:
  one file of one commit, or a whole commit.
- `POST /api/sessions/{session_id}/open` — body: `path`; opens the file on
  this laptop with whatever opens it. Answers: `opened`, `path`.
- `GET /api/files/heatmap?project=` — touches aggregated per date and per
  file entry. Without `project`, every project: a file is then keyed by
  `project::path` (`key` on each file row, and in `matrix` and `cells`).

---

## Entries

Every lens has the same trio, and a fourth route where it has mutable
columns:

```
GET  /api/<base>             # list  — {"total": n, "<listKey>": [rows]}
GET  /api/<base>/{id}        # detail — {"metadata", "l2", "l3", "l4", "text", …}
POST /api/<base>             # create — CSV row + MD document, 201 (see the repeat rule)
POST /api/<base>/{id}/update # lifecycle fields and/or the text; unknown fields ignored
```

Every list takes `project`, `agent_id` (alias `agent`), `from_date` (alias
`from`), `to_date` (alias `to`) and `limit`, plus the extra filters below.
`?with_l2=1` (alias `with_desc=1`) attaches each row's text inline, one
request instead of N; on tasks it attaches `description`, `turns_n` and
`turn_last` instead.

| Lens · routes | Extra list filters | Mutable via `/update` | Detail extras |
|---|---|---|---|
| `/api/activity` · `/api/activity/{id}` | `goal_id`, `activity_type`, `min_duration`, `max_duration` | — | for external pipelines; agents never post it |
| `/api/architecture` · `/api/architecture/{id}` | — | — | see **Architecture** |
| `/api/artifacts` · `/api/artifacts/{id}` · `/api/artifacts/{id}/update` | — | `status`, `tags` | see **Artifacts** |
| `/api/decisions` · `/api/decisions/{id}` · `/api/decisions/{id}/update` | `source`, `related_goal_id` | `tags`, `weight` | — . A new decision's answer carries `similar`: the project's one decision most like it (`id`, `decision`, `created`, `score`), with a line in `warnings`; never refused |
| `/api/files` · `/api/files/{id}` · `/api/files/{id}/update` | `trigger_lens` | `files_ignored_n`, `files_important_n` | `paths` (see below) |
| `/api/goals` · `/api/goals/{id}` · `/api/goals/{id}/update` | `status`, `parent_goal_id`, `sprint_id`, `root_only` | `confidence_pct`, `retro_outcome`, `sprint_id`, `status`, `success_comment`, `time_est` | `children`. **Retired**: the product no longer writes goals; the routes stay so pre-task data still reads, and sprints still join the rows they have |
| `/api/ideas` · `/api/ideas/{id}` | `tag` | — | `body`. Legacy reader — the library retired in favour of tasks |
| `/api/notes` · `/api/notes/{id}` | `tag` | — | `body`. Legacy reader |
| `/api/problems` · `/api/problems/{id}` · `/api/problems/{id}/update` | `tag`, `severity`, `status`, `search` | `archived_at` (operator), `resolved_date`, `severity`, `status`, `tags` | see **Kept messages and skills** |
| `/api/prompt-runs` · `/api/prompt-runs/{id}` · `/api/prompt-runs/{id}/update` | — | `intervention`, `note`, `regression`, `score`, `task_success` | see **Prompts** |
| `/api/prompts` · `/api/prompts/{id}` · `/api/prompts/{id}/update` | `tag` | `archived_at`, `marks`, `status`, `tags`, `title` | see **Prompts** — the list and detail routes are shadowed |
| `/api/rules` · `/api/rules/{id}` · `/api/rules/{id}/update` | `tag`, `auto`, `kind`, `severity` (alias `importance`), `status` | `auto`, `kind`, `severity`, `status`, `tags` | see **Kept messages and skills** |
| `/api/scans` · `/api/scans/{id}` · `/api/scans/{id}/update` | — | `summary`, `why`, `deltas`, `proof` | see **Standups and scans** |
| `/api/skills` · `/api/skills/{id}` · `/api/skills/{id}/update` | — | `status`, `tags` | see **Kept messages and skills** |
| `/api/snippets` · `/api/snippets/{id}` | `project` only | via `/api/snippets/{id}/update` | — |
| `/api/sprints` · `/api/sprints/{id}` · `/api/sprints/{id}/update` | `status`; dates map to `started_date`/`ended_date` | `bet_days`, `confidence_pct`, `ended_date`, `goals_declared_n`, `goals_shipped_n`, `name`, `started_date`, `status`, `theme`, `time_budget_h` | `goals`; see **Tasks** |
| `/api/standups` · `/api/standups/{id}` · `/api/standups/{id}/update` | — | `blockers_n`, `goals_closed_n`, `goals_open_n`, `hours_today` | see **Standups and scans** |
| `/api/tasks` · `/api/tasks/{id}` · `/api/tasks/{id}/update` | `status`, `assignee`, `priority`, `lane` | see **Tasks** | see **Tasks** |
| `/api/time-entries` · `/api/time-entries/{id}` · `/api/time-entries/{id}/update` | `goal_id`, `sprint_id`, `running` | `duration_min`, `ended_at`, `goal_id`, `note`, `share_pct`, `sprint_id`, `started_at` | see **Operator-only admin** |
| `/api/visions` · `/api/visions/{id}` · `/api/visions/{id}/update` | `tag`, `category`, `impact`, `search` | `archived_at` (operator), `category`, `effort`, `impact`, `tags` | see **Kept messages and skills** |
| `/api/entrypoints` · `/api/entrypoints/{id}` · `/api/entrypoints/{id}/update` | `tag`, `status`, `search` | `topic`, `status` (`open`, `closed`), `tags`; an agent changes `topic` and `tags` only | see **Entry points** |

Writes an agent may not make (422 with the reason): `sprints` (the operator
plans them), `prompts` (harvested from the chat
log instead), `skills` (use `skill_draft`), `artifacts` (use `artifact_write`).

`children_n` on goals is always derived from the actual child rows; the
stored CSV value is ignored, so counts cannot drift.

Routes that do not follow the trio:

- `POST /api/files` also takes `paths`: one record per modified file —
  `path`, and optionally `action`, `lines_add`, `lines_del`, `importance`,
  `blast_radius`, `test_coverage`, `novelty`, `security_surface`,
  `agent_confidence`, `tags`, `why`. It is stored as YAML frontmatter on the
  detail document and comes back from `GET /api/files/{id}` as `paths`.
  `prev_file_id` chains per project; when the project's registered path is a
  git repo, missing line counts are filled in from git.
- `POST /api/snippets/{snippet_id}/update` — answers: `snippet`.
- `POST /api/snippets/{snippet_id}/delete` — answers: `deleted`.

---

## Tasks

The board, its blocks, and everything hung off a task.

- `GET /api/tasks` · `GET /api/tasks/{id}` · `POST /api/tasks` —
  The task list accepts `review_queue=yes` to read all open agent handovers
  and tasks in Review, including manually moved tasks. An explicit `limit`
  still applies. Create takes the text in `description`; turns come later.
  The operator's create may add `title_from: "message"` and `title_source`
  (`<agent_id>#<turn>`, `…/reply`): the server titles the task from that
  message for now, and the title waits for that chat's agent, who sets it
  once with `title` on update (the hook's `#task-title` notice asks); an
  operator rename first ends the wait.
  An agent retrying an unfinished `#now` or `#now-todo` create may repeat
  the exact body without a status after ordinary chat turns or a restart.
  The server uses the original chat turn and column and completes its history.
  A newer task command starts a new turn for this purpose. After completion,
  an ordinary create can use the same title. While a create is unfinished,
  an identical keyless request counts as its retry; send `status: "agent"`
  to distinguish a separate finding after an ordinary turn.
  Before the task row exists, recovery relies on a temporary receipt in
  `write_requests/now-create`. Each chat has one slot, cleared on success.
  The task row's saved follow-ups cover a missing or damaged receipt after
  the row lands. If both records are absent, a later keyless request follows
  the current chat turn. A saved request identifies the original row even
  after an operator edit; completing the history preserves that edit.
  For pre-upgrade rows the submitted fields must match the saved values,
  including title, tags and any supplied lane. An ambiguous match is a new card.
  Deleting the original card ends its retry. An unavailable receipt directory still permits the
  ordinary task write.
  For a card filed on the agent's own initiative, `lane` uses an existing
  lane or creates one in the Agents group. A similar name is refused
  with suggestions. The task rows carry `lane_kind` (`agent` or empty)
  and `lane_choice` (empty or a JSON cell with `name` and `options`).
- `POST /api/tasks/{task_id}/lane-choice` — operator only. Body: `lane`,
  the proposed name or one of the card's suggestions. Assigns the existing
  card and clears its unresolved choice.
- `GET /api/tasks/lanes?project=` lists lane names the operator saved on
  the board, including empty ones. `POST /api/tasks/lanes` takes `project`,
  `lane` and `op` (`add`, `remove` or `rename` with `previous`).
- `POST /api/tasks/lanes/promote` — operator only. Body: `project`, `lane`.
  Moves a lane and its tasks out of the Agents group.
- `GET /api/tasks/easy?project=` lists marked, unfinished, unclaimed tasks
  on the project board. Tasks with a think mark stay with the operator.
- `POST /api/tasks/{task_id}/easy` sets or clears the easy mark with
  `{marked: true|false}`, or clears just its claim with `{release: true}`.
  This is an operator action. Clearing the mark also clears the claim.
- `POST /api/tasks/{task_id}/easy-take` claims an available task for the
  agent stamped by MCP. The same chat can retry its claim. A competing
  claim gets 409 with the claiming chat's id.
  **Chat capture order.** The mark follows the latest captured `#easy` or
  `#easy-off` command. If the index sees a later `#easy` before an earlier
  `#easy-off`, the earlier command releases a claim whose saved time is
  before the re-mark. A temporarily unavailable re-mark defers the release
  until its captured turn can be read. When the claim and the re-mark have
  the same recorded second, the claim stays because the saved time cannot distinguish their
  order. The operator can release it in the task window.
- `POST /api/tasks/{task_id}/update` — body: `title`, `description`,
  `status`, `turn` (which round to rewrite), plus the mutable columns
  (`assignee`, `priority`, `lane`, `sprint_id`, `remember`, `today_on`,
  `stack_id`, `resurface_on`, `resurface_to`, `resurface_every_days`, …).
  Status is the operator's; an agent that sets it is refused, unless the
  task has auto-manage on, or the agent drops its own card from the agent
  column (`done-archived`). Lane, assignee, impact, effort, position,
  projects, priority, due date and the switches are the operator's too;
  an agent's tags are `ag_*`. `comment`
  adds a note after the task's text, under `--- comment from agent:` (an
  agent's). A comment can carry a `request_id` of 1–128 printable characters
  with no surrounding whitespace. Retry the same update with the same ID.
  Each new ID appends a comment, including repeated text. IDs are scoped to
  the task and actor. Reusing one for a different update returns 409. Without
  an explicit ID, a late agent retry after the one-minute window can append a second comment. On a #now card an agent's
  `description` is refused, since its text is the operator's message. An agent changes
  `title`, `description` and `today_on` only on a task it created (the
  task's `agent_id`); on the operator's or another agent's task they are
  refused, naming the creator. `comment` is open to every agent on any
  task. The one exception is the waiting title of a task made from a
  message (above).
  `think: true | false` sets or removes the operator's think mark (the
  columns `think_at`, `think_by`; `#think` / `#think-off` in a chat do the
  same). An agent sending `think` is refused. While the mark is on, an
  agent's change of `status`, `lane` or `assignee`, its
  `POST /api/tasks/{task_id}/report`, its archive and its move to another
  project are refused with a reason that names the mark; comments, notes, evidence and links stay
  open. The operator is never refused; the operator's `#done` closes the
  task and clears the mark. A refused update names every reason at once: a
  task that is not there alone (404), then who may change what (the mark,
  the operator's switches, the card's creator, the status), then the values
  (vocabulary, tags, lengths, shapes).
- `POST /api/tasks/{task_id}/turn` — the next round of instruction. Body:
  `text`, `actor`, `created_date`, `created_time`, `request_id` (optional: the
  same round sent again under it is not written twice). Answers: `task`, `turn`,
  `turns`, `description`, `ref`, `existing`, `warnings`.
- `GET /api/tasks/{task_id}/events` — every field change appended by
  `/update`, newest first.
- `GET /api/tasks/{task_id}/work` — the task's commits and files: the ones
  signed (`Task:`) or linked to it, then what the repository saw in its
  stretch of a chat. The operator opens a stretch — a message that names the
  task, or the `#now` that started it — and closes it by naming another task;
  an agent naming a task in its answer opens and closes nothing (the turn
  still shows under the task's mentions). After a pause the stretch goes on
  only into a session that names the task again. A commit several chats saw
  appear is the chat's whose `git commit` call was running when it was made
  (the hook records these calls for Claude Code, Codex and OpenCode), else
  whose tools touched its files, else whose turn was running; when nothing
  tells, it is nobody's until linked (stamps from before the calls were
  recorded keep the chat that stamped it first). An uncommitted file
  counts when a task turn records a tool edit or a dirty-tree change.
  Files with competing edit evidence are listed under `unattributed`
  and excluded from task totals. Answers: `task_id`, `work`.
- `POST /api/tasks/{task_id}/commits` — `{shas: [sha …]}` (7–40 hex): the
  agent (MCP `task_control`, op `commits`) or the operator links commits that carry no
  `Task:` line to this task. Answers `linked` (the new ones) and the task's
  `work`. A commit's own `Task: tk_…` line does the same without a call.
  A hash is accepted from any repository of the task (`taskwork.task_repos`):
  its project's, those of the codes in its `projects` and of the projects it
  moved from, and those of the chats that named it; `repositories` maps each
  linked commit outside the project's own repository to where it is. The
  task's `work` (GET `/api/tasks/{task_id}/work`) reads the same set, merged
  newest first.
- `POST /api/tasks/{task_id}/move` — `{to}`: the task moves to project `to`
  and keeps its id (MCP `task_control {op: "move", id, project}`). The operator, or an agent at task level
  3 that is a member of both projects. `project` becomes `to`, `projects`
  loses the old project (the card leaves its board), the column and the
  document stay, the lane stays when a live card of `to` carries it (else it
  is cleared), a topic of the old project, a stack (its next card becomes
  the head), a sprint and milestone links are let go, and its notes,
  evidence, story requests and story images move with it. The
  history gets `project` (old → new) and «moved from A to B, by …». Refused
  with every reason at once, writing nothing, the most general first: no
  such task or project (404, alone); an agent below level 3 or not a member
  of `to` (403, both named, nothing else said); then together a done or
  archived task (409), the same project (409) and, for an agent, a task with
  the operator's think mark (422, naming the mark; the operator's move keeps
  the mark). Answers `task_id`, `from`, `to`, `lane`, `projects`, `lane_cleared`,
  `topic_dropped`, `stack_dropped`, `sprint_dropped`, `milestones_dropped`, `where`, `said`.
  The operator can include `projects` as a comma-separated list of known
  codes that includes `to`, together with `projects_from: {project, projects}`
  from the opened card. This sets home and membership in one write under
  the same move rules. `/update` also accepts `projects_from` with `projects`.
  Both routes refuse an outdated home or membership with 409 before any write.
- `GET /api/commits/signed?project=&days=7` — per project with a repository:
  commits in the last `days` days, how many carry a `Task:` line (`signed`),
  how many were linked later (`linked`), and the same by the `Agent:` line.
- `GET /api/git/commit?repo=<project>&sha=<7–40 hex>[&diff=1]` — one commit
  of a project's repository, read only (the terminal window's commit card,
  and its check before a printed hash is underlined). `repo` is a project
  code, never a path. Answers `sha`, `short`, `subject`, `author`, `at`,
  `files` (`path`, `add`, `del`), `add`, `del`, `tasks` (its `Task:` lines),
  `agent`; with `diff=1` also `diff` (cut at 400 000 characters, `diff_cut`).
  404 for an unknown project, a project with no repository, or a hash that
  is not one of its commits.
- `GET /api/tasks/{task_id}/mentions` — every captured turn naming this
  task, newest first. Copying a task puts its id in the text (`tk_… · Title`)
  and the chat reading scans every turn for task ids (`tk_…`, readable ids too), so
  mentions cost nothing extra and need no ledger. `?full=1` adds the task's
  thread: `turns`, each once, with `why` (`mention`; `done` — inside a
  stretch a #done closed; `next` — after a mention no #done closed, up to
  the next task the operator names), `roles` (which sides named it), the
  operator's message `said` and the agent's `reply`, whole; and
  `done_turns`, `next_turns`, `has_done`.
- `GET /api/tasks/mentions/summary?project=` — per task: count and last
  mention.
- `GET /api/tasks/mentions/by-agent?project=` — the same, per agent lane.
- `GET /api/tasks/status-since?project=` — per task, when it entered its
  current column.
- `GET /api/tasks/timeline?project=&window=&limit=` — per task: creation,
  status changes and everything else that happened to it. `window` ∈ day ·
  week · month · all (since the project's first event).
- `POST /api/tasks/{task_id}/link` — body: `to`, `kind` ∈ blocks · relates ·
  parent, `actor?`. Answers: `created`, `link`.
- `GET /api/tasks/{task_id}/links` — both directions, resolved.
- `GET /api/tasks/links?project=` — every link touching a task of the
  project, home or member.
- `POST /api/tasks/links/{link_id}/update` — body: `kind?`, `reverse?`,
  `actor?`. Same rules as a new link. Answers: `link` (new id), `changed`.
- `POST /api/tasks/links/{link_id}/delete` — body: `actor`. Answers: `deleted`.
- `POST /api/tasks/{task_id}/archive` — body: `actor`; hides the task from
  the board, keeps everything, reversible.
- `POST /api/tasks/{task_id}/restore` — body: `actor`; the undo.
- `POST /api/tasks/{task_id}/delete` — moves row, detail document, events,
  links and story notes to `.trash/`. Answers: `deleted`, `moved`, `trash`.

### The agent-done loop

An agent reports; the operator judges. The report is never the verdict.

- `POST /api/tasks/{task_id}/report` — body: `agent_id`, `summary`, optional
  `handover` (`done`, `not_promised`, `evidence`, `questions`), and optional
  structured 4D handover fields `leftovers`, `questions`, `before_after`, `evidence`, `human_attention`
  (`internal` · `may_need` · `critical`) and `reported_files_n`. The report
  writes a note attached to the task and returns its `handover_note_id`,
  `op_id`, `submission_id` and `agent_state`. Agent-origin `internal` tasks
  with a commit of theirs in Git and no open items auto-close on the agent layer
  (`auto_close_internal`);
  others enter `review` (`inspect` or `ready_to_close`). Answers:
  `task_id`, `status`, `recorded`, `moved`, `auto_manage`, `evidence`,
  `evidence_extra`, `evidence_prompt`, `evidence_prompt_id`, `next` — the
  instructions for the evidence the report owes. Refused with every reason
  at once after the 404: no `agent_id`, the think mark, the summary's shape
  and length. An archived task is refused (409) on the file, under its lock.
- `GET /api/tasks/board` — `?project=`, `layer?` (`agent` · `my`), `status?` (a
  column of that layer), `priority?`, `ready?`, `part_of?`, `q?`, `limit?`. One
  line a card for an agent. `ready=true` keeps what an agent may take now.
  Answers: `project`, `total`, `tasks`.
- `GET /api/tasks/{task_id}/pack` — one task whole, each thing once: `turns`,
  `part_of`, `siblings`, `subtasks`, `board`, `participants`, `card`, `answers`,
  `batches`, `notes`, `thread`, `work`.
- `POST /api/tasks/{task_id}/start` — an agent's. Body: `request_id`, `role?`
  (`working` · `coordinating` · `reviewing`), `takeover?`, `cwd?`. Records the
  chat as a participant with its model, effort, Git copy and branch, claims an
  `#easy` task and moves the card to `doing` on the Agent board. Answers the pack.
  409 while the task waits for the operator's answer.
- `POST /api/tasks/{task_id}/progress` — an agent's. Body: `request_id`, `note?`,
  `human_attention?` (only upward). One milestone in the task's thread.
- `POST /api/tasks/{task_id}/park` — an agent's. Body: `request_id`, `reason`,
  `drop?`. The card is `parked` on the Agent board and its participants stop.
  `drop` also archives a card the agent made in the `agent` column.
- `POST /api/tasks/{task_id}/agent-move` — MCP (`task_control`, op `substage`) or the board. Body:
  `request_id`, `agent_status` (`todo` · `doing` · `review` · `done` · `parked`),
  `agent_substage?`, `reason`, `role?`, `ball?`, `waiting_on?`, `worktree?`,
  `branch?`, `sha?`, `next_step?`, `goal_check?`, `questions?`. Enforces the
  looping Review invariant: when `ball` is `operator` or `questions` is
  non-empty, the task enters `review` (`clarify`). Answers: `task_id`, `op_id`,
  `agent_state`, `open_items`.
- `POST /api/tasks/{task_id}/takeover` — Body:
  `request_id`, `expected_seq`, `expected_owner?`, `reason`, `role?`,
  `worktree?`, `branch?`, `sha?`, `next_step?`. Compare-and-swap ownership
  transfer on the agent board; 409 with `current_seq`, `owner_agent`,
  `agent_status` when another transition landed first.
- `POST /api/tasks/{task_id}/assess` — Body: `request_id`,
  `complexity?` (`simple` · `complex`), `clarity?` (`clear` · `needs_answer` ·
  `ambiguous`), `user_impact?` (`internal` · `user_facing`), `human_attention?`
  (`internal` · `may_need` · `critical`), `comment?`. Disputing another actor's
  non-empty axis without `comment` or lowering `critical` as an agent returns
  422; human tasks without `#easy` have a `may_need` floor.
- `GET /api/control-center` — `?project=` (optional). Snapshot of the Control
  Center 3x3 matrix (`to_launch` · `doing_blocked` · `to_accept` by `critical`
  · `may_need` · `internal`): active single-card task projections (`cards`),
  coordinator summary batches (`batches`), and `counts` (`my_desk`,
  `coordinator`). Synthesizes cards on read for existing `review` / pending-report
  tasks without rows in `task_entries.csv`.
- `POST /api/control-center/batches` — MCP (`task_control`, op `batch`) or operator.
  Body: `request_id`, `project?`, `stage`, `human_attention`, `title`,
  `summary?`, `intro_md?`, `sections?` (`[{task_id, slice_md}]`), `body_md?`,
  `task_ids`. Creates a summary note (`nt_…`, `kind: review`) with `### tk_…`
  sections, records `control_center_batches.csv`, and packs matching open cards.
- `POST /api/control-center/undo` — operator only. Body: `op_id`, `task_id?`,
  `request_id?`. Compensates a batch verdict, a single task verdict, or a
  Control Center batch creation.
- `GET /api/tasks/{task_id}/thread` — full task thread:
  `task_text`, chronological `entries` (`progress` and `decision`), per-task
  `batch_slices` (`intro_md` + own `slice_md` only), `item_comments`,
  `active_card`, and 4D state. Agents receive no `chat_fragment` entries from
  disabled chats. The operator still sees them in the browser.
- `POST /api/tasks/{task_id}/entries` — an agent's or the operator's.
  Body: `request_id`, `entry_class` (`progress` · `decision`), `kind`,
  `stage?`, `ball?`, `headline?` (optional when `choices` is non-empty),
  `body_md?`, `choices?`, `leftovers?`, `before_after?`, `evidence?`,
  `supersedes_entry_id?`, `human_attention?`, `branch?`, `worktree?`, `sha?`,
  `next_step?`. Appends to `task_entries.csv`; open `decision` entries merge
  into one active Control Center card per task.
- `POST /api/tasks/{task_id}/comments` — operator only. Body: `request_id`,
  `batch_note_id?`, `request_details?`, `comments`
  (`[{target_key, target_label, entry_id?, comment}]`). Records inline per-node
  comments in `task_item_comments.csv` and delivers an `[SP]` message to the
  responsible agent via `review_outbox` without changing task stage.
- `POST /api/tasks/{task_id}/verdict` — operator only. Body: `request_id`,
  `expected_submission_id`, `expected_seq?`, `action` (`launch_to_doing` ·
  `answer_and_resume` · `pause_to_todo` · `archive_proposal` · `accept_to_done` ·
  `send_back` · `set_attention`), `priority?`, `think?`, `comment?`,
  `human_attention?`, `choice_answers?`, `item_comments?`,
  `item_resolutions?` (`{item_id, resolution, comment?}`).
  Resolves open handover items and decisions, optionally spawns follow-up tasks
  (`new_task`, `think_task`), updates the board and queues agent notifications
  in `sp.sqlite`.
- `POST /api/tasks/batch-verdict` — operator only. Body: `request_id`,
  `action?`, `items` (`[{task_id, expected_submission_id, action?, ...}]`).
  Applies valid items and reports stale or locked ones per task without
  aborting the batch. Answers: `op_id`, `committed_n`, `rejected_n`, `results`.
- `POST /api/tasks/{task_id}/undo-verdict` — operator only. Body:
  `verdict_op_id`, `request_id?`. Appends compensating state and item rows,
  archives untouched spawned tasks, and atomically suppresses or compensates
  pending notifications in `sp.sqlite`.
- `POST /api/tasks/{task_id}/accept` — operator only. Body carries the
  selected `status` and `report` stamp (`by`, `at`, `note`, `note_id`,
  `version`). The normal action requires a pending handover. With
  `batch: true`, an open task from a review note can also be accepted.
  The server compares the snapshot under the task lock and replies 409
  if the task is closed or the selected result has changed.
- `POST /api/tasks/{task_id}/send-back` requires an operator session. Send
  the same report stamp as Accept, using empty strings for missing values.
  Legacy reports use `{by, at, note}` without a note version. Include `reason` (up to 500 characters) and an
  optional `comment` (up to 4000). An empty reason requires `confirm_empty: true`.
  A changed or closed handover returns 409. Two identical reports by one agent
  within the same second count as one. A successful return moves the task to
  Doing, clears the handover and records the reason before sending the message.
  If the message reaches the ledger, the response includes its `message_id`
  and `waiting` state. If recording the message fails, the task still moves
  and the response includes `return_id` and `message_error`. Post
  `{resend: return_id}` to the same route to retry that stored message.
- `GET /api/tasks/{task_id}/evidence` — the task's evidence with git's
  account of the same work beside it. Query: `path`, `paths`, `changes`,
  `start_here`. Answers: `task_id`, `evidence`, `missing`, `work`.
- `POST /api/tasks/{task_id}/evidence` — body: `agent_id`, `items`.
  Answers: `task_id`, `saved`, `existing`. A missing task is the 404 before
  anything; every bad item is named, by its index.
- `GET /api/tasks/{task_id}/evidence/ask` — `#evidence`: the same
  instructions a done-report would have carried. Answers: `task_id`, `next`,
  `work`, `evidence_prompt`, `evidence_prompt_id`, `evidence_extra`.
- `GET /api/tasks/evidence/summary?project=` — counts per task. Answers:
  `evidence`, `images`.
- `GET /api/tasks/evidence/{evidence_id}/file` — the stored file itself.
- `POST /api/tasks/evidence/{evidence_id}/delete` — answers: `deleted`,
  `task_id`.
- `GET /api/evidence-prompts` — the saved asks the loop can use.
- `POST /api/evidence-prompts` — body: `id`, `name`, `text`, `make_default`.
  Answers: `saved`.
- `POST /api/evidence-prompts/{prompt_id}/delete`.

### Story notes, docs and press releases

- `POST /api/tasks/{task_id}/notes` — body: `type` ∈ article · post ·
  release, `body`, `template?`, `actor?`. Within two minutes, a repeat of
  the same note by the same author returns it with 200 and `existing: true`.
  A new note returns 201 and records its timestamp with the UTC offset.
  An older timestamp without an offset is interpreted in the server's
  local timezone for retry matching. Existing note IDs stay valid.
- `GET /api/tasks/{task_id}/notes` — the notes of one task.
- `GET /api/tasks/notes?project=` — every story note of the project's tasks.
- `GET /api/tasks/notes/summary?project=` — counts per task.
- `POST /api/tasks/notes/{note_id}/update` — body: `type`, `body`. Answers:
  `note`.
- `POST /api/tasks/notes/{note_id}/delete` — answers: `deleted`.
- `GET /api/docs` · `POST /api/docs` — the Storyboard. Create body:
  `project`, `kind`, `title`, `actor`. Answers: `doc`.
- `GET /api/docs/{doc_id}` — the doc with its items in order. Answers:
  `doc`, `items`, `versions` (newest first: `id`, `created_at`, `agent_id`
  — an agent, or `operator` for a pasted one — `body`, `note`), `mentions`.
- `POST /api/docs/{doc_id}/update` — title and the doc's own fields.
  Answers: `doc`.
- `POST /api/docs/{doc_id}/delete` — answers: `deleted`.
- `GET /api/docs/{doc_id}/pack` — the whole doc as one text, for sending.
  It tells the agent to post its result with the MCP tool `doc_version`.
- `POST /api/docs/{doc_id}/items` — body: `note_id` places a note, `text`
  adds a free block, `position?`. Answers: `item_id`, `items`.
- `POST /api/docs/{doc_id}/items/{item_id}/update` — body: `text`.
- `POST /api/docs/{doc_id}/items/{item_id}/delete`.
- `POST /api/docs/{doc_id}/reorder` — body: `item_ids`, the new order.
- `POST /api/docs/{doc_id}/versions` — the finished text, kept, dated and
  signed; the doc's status becomes `drafted`. An agent posts it with the MCP
  tool `doc_version {id, body, note?}` (identity stamped); the operator
  pastes one from the Storyboard. Body: `body` (markdown, required, at most
  200 000 characters), `note?` (one line, at most 400), `agent_id`.
  Answers: `version`, `n` (the doc's version count), `doc` (`id`,
  `title`); the same text from the same writer in the same minute answers
  200 with `existing: true`. 404 for an unknown doc; a `dc_…` id that
  names a decision says so.
- `GET /api/story/templates` — answers: `kinds`, `types`, `templates`.
- `POST /api/tasks/{task_id}/story-requests` — the operator asks for a
  piece. Body: `type?`, `focus?`, `brief_id?`, `brief?`, `style_id?`,
  `style?`, `actor?`. Answers: `request`, `prompt`.
- `GET /api/tasks/{task_id}/story-requests` — answers: `requests`, `total`.
- `GET /api/story/requests/{request_id}/prompt` — the prompt as sent.
- `POST /api/story/requests/{request_id}/cancel` — answers: `request`.
- `POST /api/tasks/{task_id}/story` — the agent answers a request. Body:
  `request_id`, `agent_id`, `body`, `images?` (`title`, `data_base64`,
  `ext`). Answers: `note`, `images`, `request_id`. A missing task or request
  (404) and a request of another task (422) are each the only reason; the
  rest — the request's state, the agent, the body, each image — are named
  together.
- `GET /api/story/images?…` — answers: `images`, `total`.
- `GET /api/story/images/{image_id}/file` — the image itself.
- `GET /api/story/prompts` — the saved brief and style presets.
- `POST /api/story/prompts` — body: `part`, `name`, `text`, `id?`. Answers:
  `part`, `preset`.
- `POST /api/story/prompts/{preset_id}/delete` — answers: `deleted`, `part`.

### Sprints — blocks of work

- `GET /api/sprints/board?project=` — the board strip: every active sprint
  with everything the strip draws.
- `GET /api/sprints/deck` — every running block of every project, one call.
- `GET /api/sprints/timeline?project=` — every sprint, running and ended,
  with its window.
- `GET /api/sprints/{sprint_id}/dossier` — one sprint in full: the planned
  days, how it ran, the tasks, both retros.
- `GET /api/sprints/{sprint_id}/series` — per-day series derived from the
  ledgers.
- `POST /api/sprints/{sprint_id}/delete` — for a sprint that should not
  exist; real endings are a status change. Answers: `deleted`, `sprint_rows`,
  `tasks_freed`, `trash`.

### Boards — multi-project tasks

- `GET /api/boards` — the saved boards.
- `POST /api/boards` — body: `name`, `projects?`; with no projects the board
  is standalone and mints its own code.
- `POST /api/boards/{board_id}/update` — body: `name`, `projects`.
- `POST /api/boards/{board_id}/delete` — the board is forgotten; tasks are
  never touched. Answers: `deleted`.

---

## Kept messages and skills

A message tagged `#vision`, `#rule`, `#problem`, `#entrypoint`, `#skill`, `#artifact` or
`#publish` is adopted into its ledger on the way past the next list or detail read. The
kept text stays verbatim; the *interpretation* is what an agent or the
operator writes about it, as a new version under `kept_versions/`.

- `POST /api/visions/{item_id}/interpretation`
- `POST /api/rules/{item_id}/interpretation`
- `POST /api/problems/{item_id}/interpretation`
- `POST /api/entrypoints/{item_id}/interpretation` — the entry point's record: What, Where, How, State, Next; an agent writes it only from the chat that chose the topic last with `#entrypoint` (made it, chose it in answer to the question, or typed its exact name), and only on a topic of its chat's project. `item_id` may be the id the hook named for the command; 409 while the operator has not chosen its topic. Each version keeps its chat (`by`, `command` in `kept.versions`); `kept.renames` lists each change of the topic's name, oldest first (`at`, `old`, `new`, `agent_id`, `command_id`). No word limit: at most 200 000 characters (the file size guard), where the other lenses take 20 000
- `POST /api/artifacts/{item_id}/interpretation`
  — all five: body `text` (at most 20 000 characters; an entry point's record 200 000), `note?`. Answers: `metadata`, `kept` (the
  versions). 422 if the entry was posted rather than kept, since then its
  text belongs to `update_entry`.
- `POST /api/problems/{item_id}/rule` — the operator writes a rule on the
  basis of a problem. Body: `text`, `title?`. Answers: `metadata`, `kept`.
- `GET /api/examples/state` — the example vision, rule, problem and skill
  ids: `present`, `removed`, `all`.
- `POST /api/examples/remove` — take the examples out. Answers: `removed`.
- `POST /api/examples/restore` — put them back. Answers: `added`.

**Publish** (`#publish`, the operator's: what shipped, worth telling): the
cards are the kept kind `publish` (`GET /api/publish`, `POST /api/publish`, `GET /api/publish/{id}`,
`POST /api/publish/{id}/update` — `tags`; `POST /api/publish/{id}/interpretation` is
the operator's edit of the text, the same as the page's `text` route); an agent's
write there is refused: it writes a card with MCP `publish_write`. The Publish page reads and writes under
`/api/publishing` (the Publish API): `GET /api/publishing?project=` (the
cards with their sources, text and context versions, and what was attached
— tasks, notes, commits, files, images, links — and placements; the
documents with their versions and items) ·
`POST /api/publishing/cards/{card_id}/write` (`text?`, `context?`, `note?`,
`base?`, `tasks?`, `notes?`, `commits?`, `links?`, `files?`, `images?`,
`merge?` — the agent with MCP `publish_write`, or the operator) ·
`POST /api/publishing/cards/{card_id}/merge` (`into`; the operator's) ·
`POST /api/publishing/sources/{source_id}/remove` (a merge taken back, or an
appended message dropped; the operator's) ·
`GET /api/publishing/cards/{card_id}` (with `history`) ·
`POST /api/publishing/cards` (`project`, `text`: a card written by hand on the page) ·
`POST /api/publishing/cards/{card_id}/text` (`text`, `note?`) ·
`POST /api/publishing/docs` (`project`, `name`; the same name answers the
existing document) · `POST /api/publishing/docs/{doc_id}/update` (`name?`,
`archived?`) · `POST /api/publishing/docs/{doc_id}/versions` (`note?`; the
current items copied) · `POST /api/publishing/docs/{doc_id}/items`
(`card_id`, `text?`, `before?`) · `GET /api/publishing/docs/{doc_id}/markdown`
(`n?`) · `POST /api/publishing/items/{item_id}/update` (`text?`, `before?`) ·
`POST /api/publishing/items/{item_id}/remove` ·
`POST /api/publishing/cards/{card_id}/attach` (attachments only, as `write`
takes them on the operator page. Agents use MCP `publish_write`. The same
attachment again is the existing one) · `GET /api/publishing/attachments/{attachment_id}/file` ·
`POST /api/publishing/attachments/{attachment_id}/remove` (the operator's).
- `GET /api/example` — the example project: `enabled`, `present`, `building`
  and the last error.
- `GET /api/example/source?agent_id=&date=&time=&kind=` — the chat message
  an entry of the example project was written after; `kind` names the
  command (scan, decision, standup, task). Answers: `source`.

Skills are kept entries with files. The ledger row is the lens; the folder
is on disk, and installing writes a copy into a project.

- `GET /api/skills` · `GET /api/skills/{id}` · `POST /api/skills` ·
  `POST /api/skills/{item_id}/update` — the lens trio plus lifecycle.
- `POST /api/skills/new` — a skill written on the Skills page. Body:
  `skill_md`, `files?`, `project?`, `tags?`.
- `POST /api/skills/{item_id}/draft` — the next version. Body: `agent_id` or
  `actor`, `skill_md`, `files?`, `note?`. The MCP tool `skill_draft` accepts only an unedited draft captured by the same agent with `#skill`.
- `GET /api/skills/{item_id}/versions/{n}` — one kept version.
- `POST /api/skills/{item_id}/install` — body: `project`, `dry_run?`,
  `force?`; writes the current version into the project's skill folders.
- `POST /api/skills/{item_id}/uninstall` — body: `project`, `force?`.
  Answers: `removed`.
- `GET /api/skills/{item_id}/copy?project=` — the copy as it is on disk, and
  which files differ from the current version.
- `POST /api/skills/{item_id}/keep-disk` — a copy was edited on disk: keep
  it as the next version. Body: `project`, `path?`.
- `GET /api/skills/found` — skill folders on this machine Slightly Parallel does not
  keep, and where they sit. Answers: `found`.
- `POST /api/skills/import` — body: `path`, `tags?`; takes a folder in
  without changing it. Answers: `skipped`.
- `GET /api/skills/usage` — uses per skill, and skills that ran but are not
  in Slightly Parallel.
- `POST /api/skills/usage/backfill` — read skill uses out of past Claude
  Code logs into the captured chats.

A built-in skill template may hold `{{part:<key>}}`; seeding puts that
contract part's body there (`{{writing-rules}}` is `{{part:writing}}`), so a
skill and the contract have one source. Built-in skills: `make-a-scan`,
`keep-the-architecture-page`, `map-the-program`, `update-the-architecture`,
`daily-standup`, `log-a-decision`, `write-a-task`, `take-easy-work`, `task-evidence`,
`make-an-artifact`, `finish-a-task`, `sp-help`.

---

## Messages between agents

The server stores messages in `<data root>/sp.sqlite`. Each message has `id` (`msg_…`), `project`,
`from_agent` (an agent id, or `operator`), `to_agent`, `text`, `sent_at`,
`reply_to`, `delivered_at`, `delivered_via` (`codex`, `terminal`, `stop`, `hook`, `inbox`,
`program` — kept in a program's mailbox, see Programs below),
`landed_at` and `landed_turn` (the prompt the marker came in as),
`read_at`. Each message is taken once, by the first way that reaches it.

The first startup after upgrading needs write access to sp.sqlite. It adds
`delivery` and `team_id` to messages and keeps schema version 1. After a
downgrade, the older server delivers pending Soft and Hard messages as
normal messages. If the original row has been removed but its request key
remains in retired_requests, retrying with that key can return a conflict.

On first startup the server imports the old ledger and its monthly archives,
checks the row counts, and renames the source files to `*.csv.imported`.
Capture hooks leave delivery receipts beside their chat for the server to
apply. Once a day and on clean shutdown, the server appends newly completed
messages to a CSV per project under `message-exports/`. Settings → Storage
controls the copy and its per-project limit (50 MB by default, 0 for unlimited).
When a copy exceeds the limit, the server removes its oldest completed messages
and logs the count and cutoff date. Above the database limit (100 MB by default),
daily cleanup removes the oldest eligible read dates until the compacted database
fits. Messages are protected for 90 working days after reading by default. A day
counts when the system sent at least 20 messages. Pending, unread and disputed
deliveries stay. Both limits are in Settings → Storage. Deletion from SQLite is
permanent and the CSV copy has its own retention. A retry with the original
request ID and payload acknowledges the same message ID without storing or
delivering its text again. A changed payload with that key still returns 409.
To export the current ledger, run `python3 sp.py export messages > export.csv`.

- `POST /api/messages` with `to: "operator"` — an agent's question about a task
  (MCP `message`). Body: `text`, `task_id?`, `choices?` (`[{prompt, options,
  multi?, recommended_idx?}]`), `blocker?`, `reply_to?`, `request_id?`. Opens a
  card on the operator's desk in Control Center and keeps the message in the
  ledger. Answers also `task_id`, `entry_id`, `stage`. 422 when no task or
  several tasks fit. The operator's answer on the card goes to the chat that
  asked, with `reply_to`.
- `POST /api/messages` — `{to, text, reply_to?, request_id?}`; an agent's through the MCP
  tool `message` (`agent_id` stamped), the operator's from the page (no
  agent). Handover keeps a pending question and its request ID in the browser tab
  until the server acknowledges the saved message or the operator cancels. Reopen
  Ask after a reload to retry. A fresh question gets a new ID even with identical text.
  404 for an unknown chat or `reply_to`, 422 for an empty text, one
  over 8,000 characters or one to itself. For Codex, the server matches the captured full thread UUID against
  the threads loaded on the local app-server under the server user's
  `CODEX_HOME` (default `~/.codex`). It sends a marker asking the chat to
  read its inbox with `turn/start` or, during a turn, `turn/steer`. The
  ledger reserves the wake before sending. An uncertain send is checked in
  thread history before another path may deliver the notice. The notice is
  also typed into a verified empty terminal input, announced on the next
  operator prompt or announced once at Stop when supported. Claude Code's
  framed composer must be unique and at the cursor. Whitespace and the
  recognized `Try "…"` placeholder count as empty. The placeholder's
  non-space characters must all be faint. Whitespace may use any styling.
  Other text keeps the notice waiting.
  The typed line never holds the body. In Claude Code and Codex the prompt hook adds the
  text of an agent's message, each line quoted, when the waiting texts fit in 6,000
  characters, and the message counts as read. Otherwise the inbox supplies it. Answers `{message, delivered_via,
  typed, waiting}`.
  With team mode on, `to` may name a place of the sender's own team, and `kind`
  moves work. `chat` is the default. `task` gives the named place new work, started, and completes what it had
  open; it needs the graph grant. `submit` takes the sender's open work and its copy's
  HEAD: 409 for uncommitted changes, without a commit of its own, or while the
  coordinator's decision is due. It asks the next place on the line: the checks of the
  team, then the places its review routes name, else the one critic, else the
  coordinator. `pass` and `changes` settle the sender's open review; `to` or `reply_to`
  chooses one of several. An answer counts only after the review's message was read: 409 otherwise,
  and for a `reply_to` whose review is over. `to` may be left out of these three. The answer holds
  `kind`, `slot`, `status` and, for a commit, `branch`, `sha` and `round`. A plain message
  sent while a review is open may bring a `hint`.
- `POST /api/messages/inbox` — `{agent_id}` (the MCP tool `messages`): the
  chat's `unread` messages, marked read now, then its `recent` read ones
  and its newest outgoing messages in `sent` (`?recent=`, default 10 per list).
  If a send gets no answer, check `sent` for it before retrying. `late` is
  there when unread messages waited `agent.message_undelivered_hours` or
  longer: how many, how old, and that they may be out of date.
- `GET /api/messages?agent_id=&project=&limit=` — the ledger, newest first
  (one chat's sent and received, one project's, or all). No write.
- `GET /api/messages/waiting` — `{total, messages}`: waiting messages with a
  draft hold or older than `agent.message_wait_minutes`. Each entry has its ID, sender, recipient,
  send time, reason code and `delivery` (`soft`, `normal` or `hard`). Draft holds also include `age_seconds`. The
  message body stays in the ordinary ledger.
  The operator sees the warning on Messages and on each rendered recipient
  tab, including sleeping or ended tabs. The sender receives the warning in
  a prompt or in the agent-visible Stop reason, including during a keep-alive
  turn. A Stop continuation that cannot block leaves it for the next prompt.
  A chat that cannot be reached is tried less and less often; after
  `agent.message_undelivered_hours` (4) its messages are `undelivered`: the
  tries end, the sender is told once for all of them, and they go in when the
  chat's hook runs or its tab is back.
- `GET /api/messages/{message_id}` — `{message, thread}`. The thread is the
  connected replies between the same two participants, in ledger order.
  Only `message` includes `delivery`. Older messages default to `normal`.
  Returns 404 for an unknown message. Does not mark messages read.
- `GET /api/messages/terminal?agent_id=&terminal=` — `{types}`: whether
  this server types the calling chat's waiting messages into that terminal.
  Claude Code's Stop hook sends a proof for its own chat and data root in
  `X-SP-Stop-Proof`. With `types: true`, the terminal delivers the notice
  once the Claude Code composer is visibly empty, at least three seconds
  have passed since the last typing, and copy mode has ended. Whitespace
  alone does not keep the composer busy. Otherwise the Stop block opens with a line
  saying the message is not an error. The lookup changes no files and
  types nothing.
- `GET /api/hooks/chat-changed?project=&agent=` — 204: a capture hook
  wrote that chat's files, and the next catalogue build the watcher starts
  reads that chat without walking every file. The hook sends the same proof
  as the Stop lookup in `X-SP-Stop-Proof`; 403 without it, for another
  chat, or for a name that is not one plain folder name. It only marks the
  chat: nothing is built and no file changes. The hook sends it and closes
  without reading the answer.

Continued typing can defer an automatic terminal wake indefinitely. The
message body stays available in the inbox, and the capture hook can
announce it on the operator's next prompt. The inbox delivers each
message body once. An automatic terminal wake is best effort. If the
server crashes mid-send and the paste may already have reached the
terminal, the message stays available on the next prompt or in the inbox.
A late terminal notice after that delivery is ignored.
If an exact late notice starts a submission, capture keeps the operator's
text that follows and processes its commands normally. A notice quoted
elsewhere in the submission stays in the operator's text.

The capture hook reads a prompt that opens with the marker as the sender's
message only when the ledger holds that id, for this chat, from that
sender, not taken before; it keeps the turn as
`<sp-message from="…" id="…">…</sp-message>` in chat.md, so no tag in it
acts. A marker the ledger does not know is the operator's text.

## Programs

A program — the test hub first — is a participant like a bot account in
Slack or an app on GitHub: its own id `prog-<name>`, a key the operator
issues, revoked with one button. It talks to Slightly Parallel only through
the MCP translator, as agents do: `python -m backend.mcp` with
`SP_PROGRAM_KEY_FILE` (or `SP_PROGRAM_KEY`) in its environment. The
translator sends the key in `X-SP-Program-Key` on every request, next to
`X-SP-Via: mcp`, and offers three tools: `whoami`, `messages` (its mailbox)
and `message` (an answer). The public guide is
[programs.md](programs.md).

The operator's routes (Settings › Programs, `sp.py program add|list|revoke`):

- `GET /api/programs` — `{programs, limits}`: each program's `id`, `name`,
  `about`, `created_at`, `revoked_at`, `last_action_at` and `last_action`
  (its newest call in the log), `key_file`, and `config`, the MCP server
  block to put into the program. Never a key or its hash.
- `POST /api/programs` — `{name, about}`: connects `prog-<name>` (lowercase
  letters, digits and inner hyphens, up to 40). Answers 201 with the row,
  `key` (shown this once), `key_file` and `config`. The key file is
  `~/.slightly-parallel/program-keys/<name>.key` (`SP_PROGRAM_KEYS_DIR`
  names another folder; a sandbox server keeps it in its data root), mode
  600; backups leave the folder out. The data root keeps only the key's
  sha256. 422 for a name outside the rule or a program connected already
  (revoke it first to issue a new key); an agent is refused.
- `POST /api/programs/{name}/revoke` — the key is refused from its next
  call. The row, the program's messages and its log stay. 404 for an
  unknown name.

What a request with a program's key may do (`server.ProgramGate`, checked
before any router): the key must be one the operator issued and did not
revoke, the request must carry `X-SP-Via: mcp`, and it must be one of three
routes. Anything else is 403 with the reason, sockets and pages included:

- `GET /api/whoami?cwd=…` — `{agent_id: "prog-<name>", kind: "program",
  name, about}`, no project and no chat.
- `POST /api/messages/inbox` — `{agent_id}`: the program's mailbox, as an
  agent's inbox answers.
- `POST /api/messages` — `{agent_id, reply_to, text, to?}`: an answer, never
  a first message. `reply_to` must name a message sent to this program
  (403 for one sent to anyone else, 422 for one the operator sent from the
  page, 404 for no message, 422 for none at all) within 7 days of it (403
  after). The answer goes to that message's sender; `to`, when given, must
  be the sender (403). At most 10 answers to one message and 30 messages a
  minute per program, counted over the ledger and its archive under the
  ledger's lock (429 with the reason).

The body's `agent_id` must be the key's program: a body that names a
program without its key, or a key with another name or none, is 403.

A message to a program (from an agent or the operator's page) is stored
with `delivered_via: "program"` at once: no terminal is tried, it never
waits or strays, and its sender gets no waiting notice. 404 for a program
that is unknown or revoked. A program's message to an agent is delivered as
any message; the notice names the sender as one:
`[SP · prog-test-hub (программа) · msg_…] Read messages {}`, and the Stop line says «a
program». The Messages page and the message card label the sender
«программа» ("program").

Every call a program makes and every refusal is one line of
`<data root>/programs/log.csv`, append-only: `at`, `program` (`?` for a key
nobody was issued), `by` (`program`, `operator` for add and revoke, `no key`
for a body that named a program without its key, `unknown key`), `action`
(`whoami`, `messages`, `message`, `other`, `added`, `revoked`), `method`,
`path`, `status`, `result` (`ok`, `refused`, `error`), `to`, `message` (the
answer's id, or the ids a mailbox read returned), `reply_to`, `count`,
`reason`. The key is never written there. The watcher ignores the
`programs/` folder.

## Notes

Notes are written by agents through the MCP tools and read back by them;
the marks, comments and the archive are the operator's.

- `GET /api/notes/list?project=&task=` — one line per note (the MCP `notes`
  tool).
- `GET /api/notes/images/{image_id}/file` — a picture of a note.
- `POST /api/notes/write` — writes a note, or a new version of one: `{agent_id,
  project, title?, kind, text, task_id?, entrypoint_id?, replaces?, id?, base?,
  images?}`. MCP `note_write`.
- `POST /api/notes/{note_id}/images` — adds a picture: `{agent_id,
  data_base64, caption?}`. MCP `note_image`.
- `POST /api/notes/{note_id}/visible` — the operator's page sends `{}` every
  three seconds while the note is in view and once on leaving or hiding it.
  Returns 204. All windows share one server timestamp per note in
  `monitor/note-readers.json`. It survives restart, stays out of backups and
  expires after ten seconds. Each pulse drops expired entries. The scheduler sends one summary
  ten seconds after the last pulse or answer, whichever was later. Even with
  a visible reader, the last answer, tick or comment starts a seven-minute
  deadline. A lost exit signal expires from the last pulse.
- `POST /api/notes/{note_id}/marks` — the operator's tick, answer or copy on
  an item: `{item, kind: tick|answer|copy, value, version?}`; `version` is the
  note version the page shows, kept with the mark (the act follows its item to
  later versions, or shows as an answer to that one).
- `POST /api/notes/{note_id}/read` — `{agent_id, seen: [marks, comments]}`:
  the chat read the note (MCP `notes {id}`, with the `seen` that
  `GET /api/notes/{note_id}/agent` answered). A next version is refused only
  over the operator's acts past what the chat has read.
- `POST /api/notes/{note_id}/archive` — `{archived: bool}`, the operator's.
- `POST /api/notes/{note_id}/subscribe` — `{agent_id, off?}` (MCP `note_subscribe`): subscribes or unsubscribes a chat to automatic summary messages for the operator's ticks, answers and comments on the note.
- `GET /api/notes/feed` and `GET /api/notes/{note_id}/full` include a
  `comments` array and a `delivery` object (`subscribers` and live per-item
  delivery status from `msgledger`) for the notes returned. `GET /api/notes/{note_id}/agent`
  includes the same comments for the MCP `notes` tool, `earlier` (answers and
  ticks on questions a later version no longer has) and `seen`; with
  `answers=true` only the operator's answers, ticks and comments, no text.
  It marks no chat's read.
  With `review_candidates=true`, the feed includes the review snapshot of
  referenced tasks for guarded batch acceptance.
- `POST /api/notes/{note_id}/comments` adds an operator comment. Send
  `{text, item?, section?, request_id?}`. Text is limited to 2,000 characters.
  Omit `item` for a note-level comment. A task report's section has a stable
  anchor based on its title. Supply the title with its anchor. For checks
  or choices, supply the section title when the same
  item text appears in multiple sections. Keep the same `request_id` when
  retrying a submission. The returned `comment` records the original label,
  section and note version.

## Pins, carried messages and forks for later

Three lists of marked messages, one route set each (`pins`, `carries`,
`forks`). A mark is the operator's: typed as `#pin`, `#carry`,
`#carry-brief` or `#fork-later` in a chat, or set here by hand.

- `GET /api/pins` · `GET /api/carries` · `GET /api/forks` — the marks of that
  list in force (`?project=&agent_id=&q=&full=1`), after adopting any new tag.
- `POST /api/pins` · `POST /api/carries` · `POST /api/forks` — marks a message:
  `{chat_agent, turn, side?, project?, session_id?, excerpt?}`; a carry also
  takes `level`: `carry` or `brief`. 201.
- `POST /api/pins/remove` · `POST /api/carries/remove` ·
  `POST /api/forks/remove` — takes the mark off: `{target}`
  (`<agent_id>#<turn>` or `<agent_id>#<turn>/reply`).
- `POST /api/forks/state` — a fork's state: `{target, state}`, where state is
  `""` (waiting), `started` or `dropped`. 404 when the message has no
  fork-later mark.
- `POST /api/carries/brief` — the brief of a `#carry-brief` message: `{target,
  text, agent_id}`. An agent's write, through the MCP tool `carry_brief`, for
  a message of its own chat only (403 for another chat's, a branch's parent
  included).

## Artifacts

An artifact is a folder the agent wrote, with a record in the ledger.

- `GET /api/artifacts` · `GET /api/artifacts/{id}` · `POST /api/artifacts` ·
  `POST /api/artifacts/{item_id}/update` — the lens trio plus `status`,
  `tags`.
- `POST /api/artifacts/new` — register a folder the operator made. Body:
  `project`, `name`, `kind`, `description`, `tags?`.
- `POST /api/artifacts/{item_id}/write` — the agent writes the folder and
  the record together (MCP `artifact_write`). Body: `agent_id` or `actor`,
  `name`, `kind`, `description`.
- `GET /api/artifacts/{item_id}/tree` — the folder listing. Answers: `id`,
  `path`, `tree`.
- `GET /api/artifacts/{item_id}/files/{path}` — one file, for previews; HTML
  is served sandboxed.
- `POST /api/artifacts/{item_id}/interpretation` — see **Kept messages**.

---

## Architecture

The architecture **ledger** is the log of what each scan changed. The
architecture **page** is the picture: what the project is, what it does now,
what it is made of and what is owed, for a team lead who was not in the
chat. One page per project, kept in versions under
`projects/<project>/architecture/vNNN.md`, in two layers.

*Computed facts* (`projectfacts.py`), with no model in the loop: `standing`
(active · paused · dormant, from the last file change against today), size,
every top-level folder with its size and last change, the newest files, the
git history with recent commit subjects, nested repositories, build files,
and what Slightly Parallel holds for the project: the data root, open tasks, recent decisions.

*Claims* (`archpage.py`), written by the agent that works in the project.
Each item reads `name — what it is · where: <path> · seen: <how the writer
knows> · made by: … · checked by: …`. The server parses them leniently,
checks every `where` against the project folder, and on read marks a claim
whose file changed after the version was written.

- `GET /api/architecture` · `GET /api/architecture/{id}` ·
  `POST /api/architecture` — the ledger trio. A create is one answer to
  "what did you do to the shape?" Body: `project`, `agent_id`,
  `created_date`, `created_time`, `trigger_lens`, `trigger_id`, `checked`,
  `changes`. Answers: `posted`, `ids`, `skipped`, `existing`, `checked`,
  `check_id`, `trigger_id`, `warnings`.
- `GET /api/architecture/page?project=&version=` — answers: `page`
  (`n`, `at`, `agent_id`, `note`, `text`, `sections[{title, body, claims[]}]`,
  `counts`), `versions`, `facts`, `word_budget`, `project`. `page` is null
  until one is written; the facts are there either way.
- `POST /api/architecture/page` — the whole next version (MCP
  `architecture_page`). Body: `project`, `agent_id`, `text`, `note?`.
  Refused without the required headings or with no claim at all. Answers:
  `project` plus `warnings`: paths not found, how many items lack `seen:`,
  words over the budget. The same text twice is one version.
- `GET /api/architecture/page/material?project=&agent_id=&cwd=` — what the next version is
  written from (MCP `architecture_material`). Answers: `project`, `facts`,
  `current_page`, `check_again` (claims not found or changed since), `next`,
  `instructions` — the contract part `architecture-page`.
  With `agent_id`, a project that is not one of that chat's projects is
  refused (403, the membership line); with `cwd`, `folder_warning` says when the
  project's registered folder is not where the chat works (a warning only).
- `GET /api/architecture/state?project=` — the screening: scans newest
  first, each with its answer.

Command `#page`; built-in skill `keep-the-architecture-page`; `make-a-scan`
updates the page as its last step when the scan changed the picture.

The **map** is the third part, for projects that are programs: every part as
a row of one kind, and what connects to what (`repomap.py`). A closed list of
twenty row kinds (runtime, framework, library, entry, surface, api, module,
service, store, data-in, data-out, external, config, build, deploy, test,
auth, job, model, step), a template per kind of program (web-service, app,
tool, library, pipeline, research, site) naming the kinds it must answer, one
column set (`kind, name, what, where, version, evidence, note`), and
relations `from · verb · to` over a closed list of verbs. Kept in versions
under `projects/<project>/map/vNNN.json`. The framework was tested on four
repositories of four kinds: every path found, every kind and verb in the
vocabulary, every relation naming a real row.

- `detect(root)` reads with no model in the loop: languages, manifests and
  what they declare, build and CI files, compose services, test folders,
  environment variables the code reads, ports it names, git.
- `GET /api/architecture/status?project=` — MCP `architecture_status`: what
  `#architecture` has to do. `form`, `page`, `map`, each `needed` with `why`:
  the last scan without its form, a scan newer than the page, the program's
  shape changed since the map (or no folder, so no map).
- `GET /api/map?project=&version=` — answers: `map` (`n`, `at`, `agent_id`,
  `note`, `template`, `map{rows, relations, notes}`, `changes{added,
  removed}` since the version before, `problems`, `by_kind`), `versions`,
  `kinds`, `verbs`, `templates`, `facts`, `project`.
- `GET /api/map/material?project=&agent_id=&cwd=` — what the next version is written from
  (MCP `map_material`). Answers: `facts`, `current_map` with its problems,
  the vocabulary, `model` (Settings › Agents), `next`, `instructions` — the
  contract part `map`.
  With `agent_id`, a project that is not one of that chat's projects is
  refused (403, the membership line); with `cwd`, `folder_warning` says when the
  project's registered folder is not where the chat works (a warning only).
- `POST /api/map` — the whole next version (MCP `map_write`). Body:
  `project`, `agent_id`, `map`, `note?`. Refused for a kind or verb outside
  the vocabulary, an unknown template, over 50 rows or 30 relations. Answers
  with `warnings`: a template kind not answered, a path not found, a relation
  naming no row, too many rows of one kind. The same map twice is one version.

Command `#map`; built-in skill `map-the-program`. The agent asks the operator
first, because mapping reads up to 40 files, and a helper agent on
`map.model` maps. The standup's own ask offers both helpers as numbered
choices; a day's numbers list the map versions written that day.

---

## Standups and scans

The standup is the project's, not an agent's: one per day, built from every
chat of that day, written the next time anyone works on the project
(`standuplib.py`). It is an ordinary entry that says which day it covers in
`for_date`; an older one names none and covers the day before it was written.

- `GET /api/standups` · `GET /api/standups/{item_id}` · `POST /api/standups`
  — the lens trio. A standup is written by name: `summary`, `deviation`
  (what went wrong), `movement` (what moved), `story` (the day told),
  `decisions`, `forgotten` (maybe forgotten), `detail`, and `for_date`.
  The project and covered day identify one standup. A repeat returns the
  existing ID. To change its content, use the update route.
- `POST /api/standups/{item_id}/update` — a standup can be rewritten whole,
  its `summary` too. An update that sends some of `story`, `decisions`,
  `forgotten` and `detail` keeps the others.
- `GET /api/standups/calendar?project=&month=YYYY-MM` — every day of the
  month with its numbers, counted with no model (`daynumbers.py`):
  `messages_n`, `chats_n`, `agents`, `session_minutes`, `tasks_created_n`,
  `tasks_done_n`, `tasks_moved_n`, `commits_n`, `files_n`, `lines_add`,
  `lines_del`, `tracked_minutes`, `decisions_n`, `standup_id`. A drag on the
  board is not a change. The Standups page draws its month from it.
  `material` carries the same `numbers` for its day plus `tasks_changed`,
  every task that changed that day with each change.
- `GET /api/standups/material?project=&date=&clip=` — MCP `standup_material`;
  `date` defaults to yesterday. Answers: `next`, `instructions` (the
  contract's "How to write it" and "Standup" parts), `model` and `ask_first`
  from Settings, plus `standup_id` when the day is written, `claimed_by`
  when another agent is writing it, `postponed`, `messages_n`, `chats_n`,
  `chats` — every message and answer of the day by chat, whole, with the
  commits each turn made (`clip=1` trims each one) — `clipped`, `chars`
  (the day's size in characters, whole and trimmed), `previous` (the last
  standup before this day, for continuity), `numbers` and `tasks_changed`.
- `GET /api/standups/day?project=&date=` — what the Standups page shows
  beside a standup's text, from the record, with no model: `tasks` (moved
  that day or named in a chat, each with its `moves` and `agents`),
  `agents` (chat, from and to, `turns_n`, `commits_n`, `agent_min`, the
  tasks, and `tool`, `cwd`, `session_ref` to resume it) and `created`
  (what the day created: `kind`, `id`, `title`).
- `POST /api/standups/claim` — body: `project`, `date`, `agent_id`. The
  first claim stands for 45 minutes. Answers: `claimed`, `standup_id`, `why`.
- `POST /api/standups/postpone` — body: `project`, `date`, `hours` (MCP
  `standup_postpone`).

Both facts live in `standup_state.json`, which the capture hook reads: the
first message of a day gets `[slightly-parallel] No standup for …` unless the day is
written, claimed or postponed. Settings: `standup.ask` (ask the operator
first, on by default), `standup.model` and `map.model`.

A decision carries `weight` — `minor · normal · major`, what undoing it
would cost — and the write warnings follow it: a minor one owes nothing
more, a normal one its alternatives, a major one also what would undo it.

- `GET /api/scans?project=` · `GET /api/scans/{scan_id}` · `POST /api/scans`
  — the scan trio; a scan is a checkpoint with a snapshot beside it.
- `POST /api/scans/{scan_id}/update` — correct one by name. Body: `summary`,
  `why`, `deltas`, `proof` (the `l1`…`l4` slots are still accepted).
  Answers: `changed`, `metadata`, `text`.
- `GET /api/logs?level=&limit=` — the server's log summed up (uptime, data root,
  rebuilds, requests by path with p50 and max, errors) and the last lines;
  `log_file` is the active file handler's `sp.log` path, `log_root` its folder
  (where `sp.log` and its archives live), `log_root_source` how that folder was
  chosen (`"program"` or `"SP_LOG_DIR"`), `log_file_bytes` is the live file, `log_archives` and `log_archive_bytes`
  the files kept beside it (every one, also those not yet compressed and
  the old rotation's), `log_archive_counted_bytes` the part the size limit
  counts (the compressed archives), `log_archive_limit_mb` that limit
  (0: none; `null` when unknown), `log_archive_limit_is_default` whether it
  is the default (50 MB), `log_archive_limit_known` whether the
  server positively knows the limit at all (false when the settings could not
  be read or validated: no archive is removed then), `log_archive_limit_reason`
  the reason when not known, `log_lines_dropped` the lines this server
  could not write to the file (they went to its stderr; see monitoring.md),
  `log_cut_failures` the times cutting the full file failed after a line
  was written (no line is lost by that);
  `GET /api/logs/text` is the same as plain text, for the health page's copy
  button and for `curl`.
- `GET /api/logs/ultra?start=&end=&slow_limit=` reads all retained ultra-log
  request data in the given Unix time range (the past day by default).
  It returns `archive`, `paths` with p50, p95 and max in milliseconds, and
  `slowest` with the measured wait and hold fields plus a trace ID.
  Git subprocess events in the archive can carry `git_subcommand` from a
  fixed set or the value `unknown`, and `git_repo` with the registered
  project code or a private
  identifier scoped to the active recorder. If a recent commit history is
  already cached, `git_history_size` gives its class: small below 100
  commits, medium below 1,000, or large. The events carry no command
  arguments or working-directory paths.
- `GET /api/checkup?cwd=&agent_id=` — `#sp`: is Slightly Parallel working for
  this chat and folder (checkup.py). `verdict`, `counts`, and `findings`, each
  with `status` (`ok`, `note`, `concern`, `unknown`), `title`, `evidence` and
  `next`: the folder's project, this chat recorded, MCP (ok only when the call
  came through the MCP tool `checkup`), capture, the contract block, hooks,
  skills, data, disk, backups, the server's memory, errors and slow requests.
  Each finding that is not fine also carries its `reason` (`chat.capture_stale`,
  `hooks.script_missing` …) and `recipe` — how to confirm, who acts (the agent
  after a yes, or only the operator), the steps, how to verify — and the answer
  the `rules` every recipe keeps (checkup_fixes.md). Reads only. `python sp.py
  check` prints it, and looks from outside when the server does not answer.
- `GET /api/checkup/fix/{reason}` — one recipe by its reason, with the rules;
  404 names the reasons there are.
- `GET /api/diagnostics/report` — one Markdown file to send when something is
  wrong (diagnostics.py), as an attachment: the machine, the server's memory
  now and at its peak, memory and load hour by hour for a day and the
  monitor's events (from the monitor), the log's memory lines, slow requests
  and warnings, the capture hooks' errors, the data's size and the tools'
  transcripts, the settings, the supervisor's output, and this summary. No
  chat text, no values from `.env`, query strings cut; home paths written from `~`. `python sp.py
  report` writes the same file, and builds it from the files alone when the
  server does not answer.
- `GET /api/capture/health` — is capture working (capturewatch.py): `missed`, `lost` (sessions of the last week, Claude Code or Codex, never recorded),
  the active Claude Code sessions in folders registered in Setup whose latest
  messages Slightly Parallel did not record (or never saw); `errors`, hook failures of
  the last day (`<data root>/.capture/errors.jsonl`); `ok` when neither.
- `GET /api/capture/import?project=&tool=` — the sessions of that project and tool (claude, codex) that
  nothing recorded and that can be read from the tool's own log (sessionimport.py): one row each,
  with its turns, first and last time and first message. Writes nothing.
- `POST /api/capture/import` `{project, tool, sessions?}` — import them as chats, marked
  `capture: import`: the chat only; a tag in an old message is never carried out. A session
  recorded meanwhile, or active in the last hour, is skipped.
- `POST /api/capture/ignore` `{project, tool, ignored}` — the operator says a tool (claude, codex,
  opencode, cursor) needs no recording in a project, or takes it back: its `lost`
  sessions stop warning and Setup drops its Connect line (`.capture/ignored.json`).
- `GET /api/monitor/now` — the system monitor (sysmon.py): the latest reading
  (`sample`), the last few minutes (`spark`), the connection check (`ping`),
  events still going on (`open`), today's counts by severity, `unseen`, what
  the monitor itself costs (`cost`), `host` facts, and the `topbar` setting.
- `GET /api/monitor/thread-stacks` — a snapshot of the server's Python threads.
  Each entry in `threads` contains the thread ID, name and stack frames with
  the filename, line number and function name. Requires a loopback connection
  and the operator's cookie. Cross-origin and MCP requests receive 403.
  The response uses `Cache-Control: no-store`.
- `GET /api/monitor/series?range=` (15m · 1h · 6h · 24h · 7d · 30d · 90d · 1y)
  or `?from=&to=` (unix seconds) — every measure over the span, about 400
  points from the finest tier that holds it: `series` columns (averages, and
  `*_max` peaks), `gaps`, and the `events` in the span.
- `GET /api/monitor/events?since=&until=&severity=&kind=&q=&limit=&days=` —
  unusual events, newest first; `days=N` adds per-day counts with the worst
  severity (`days`) and the days the monitor was reading (`watched`).
- `GET /api/monitor/events/{event_id}` — one event, with the readings and the
  heaviest processes of its moment.
- `GET /api/monitor/processes?sort=rss|cpu&limit=` — the heaviest processes
  and programs (processes summed by name) at the last scan.
- `GET /api/monitor/test-hub` returns active and waiting local test runs, with runner, owner, admission status, submission time and Linux cgroup peak memory in bytes when available.
- `GET /api/monitor/storage` — the record's file, size and rows per tier.
- `POST /api/monitor/events/{event_id}/seen` · `POST /api/monitor/events/seen`
  — mark one or all seen. `POST /api/monitor/clear` — body `what` ∈ samples ·
  events · all. The operator's only.
- `GET /api/analytics/schema` — analytics (analytics.py): the tables you can
  query — `messages`, `chats`, `tasks`, `task_events` — their columns, row
  counts, and example queries.
- `POST /api/analytics/query` — body `sql`: one SELECT or WITH, run on an
  in-memory copy with no file access, 10 seconds and 5000 rows at most;
  `{columns, rows, truncated, ms}`, or 422 saying what is wrong.
- `GET /api/stats/tasks?project=` — task statistics (statslib.py): one row per
  task on the board — `messages`, `chats`, `minutes` (active
  time in the chat), `agents`, `commits`, `files`, `add`, `del`, `created`,
  `first`, `done_at`, `lead_hours`, `work_hours`, `closed` (#done · board),
  `stretch` (done: exact, from #done · estimated · none), `reopened`, `reports`,
  and the board's side: `priority`, `assignee`, `impact`, `effort`, `tags`, `lane`,
  `due`, `starred`, `archived`, `age_days`, `in_status_days`, `status_since`,
  `moves`, `edits`, `named_in` (chats) and `activity` (the last 91 days, oldest
  first, today last). Attribution retries a failed Git history read once
  per repository. When Git history or repository discovery still fails for a
  task's repository, `commits`, `files`, `add` and `del` are `null` (`NULL`
  for `commits`, `files`, `lines_add` and `lines_del` in the analytics `tasks`
  table), alongside the nullable time fields `lead_hours`, `work_hours`,
  `age_days` and `in_status_days`. A build with incomplete history is retried
  on a later request. The analytics tasks table uses the same statistics.
- `GET /api/done-tags?agent_id=` — `#done` (donelib.py): applies every `#done`
  not applied yet (the task moves to done as the operator's move) and answers
  what this agent's latest `#done` did: `tasks` (each with `result` moved ·
  already · archived and its `stretch`), or `unnamed` when no task was named
  since the previous `#done`, and `next`. The MCP tool `task_control`, op
  `after_done`, reads it.
- `GET /api/done-tags/capture?agent_id=&capture_root=&capture_turn=` — the
  exact turn's outcome for the capture hook. A different data root returns
  409. When IDs need confirmation, the outcome includes `doubt` with each
  ID and reason and `confirmation` with the ready command.
- `POST /api/done-tags` — the same answer, and the next tasks offered after it
  (nextlib.py). Body: `agent_id`, `proposals`
  (at most three `{title, line}`; absent, null or `[]` answers exactly as the
  GET). Each proposal comes back with `n` and `similar` (up to three open tasks
  of the project: `id`, `title`, `status`, `score`), with `offer` (its id) and
  `show`, the line the agent gives the operator. A wrong shape or a fourth
  proposal is 422 before anything is applied. No offer where it does not belong
  (the `#done` closed nothing, the operator has written since, a helper chat,
  an offer already made into tasks): `proposals_ignored` says why. The MCP tool
  `task_control`, op `after_done`, posts here when it carries proposals.
- `POST /api/next-tasks/make` — the operator answered the offer: makes the
  tasks they chose in the `agent` column (tag `ag_followup`, the offer's
  project). Body: `agent_id`, `numbers`. Checked against the operator's next
  message in the chat: numbers only there must be the numbers sent; "yes" or
  "all" means every one; a command or a question chooses nothing (`skipped`);
  other text must contain each number sent. 409 when the operator has not
  answered yet or did not write a number sent. A retry answers the same tasks
  (`existing: true`). The MCP tool `task_control`, op
  `after_done` with `numbers`, posts here.
- `GET /api/next-tasks?project=&agent_id=` — every offer (`next_tasks.csv`):
  `state` offered · made · skipped, the proposals with their similar tasks,
  the `#done` turn and the tasks it closed, `chosen`, `made`; an offer still
  `offered` carries `answer_in_chat`, the operator's next message as read
  (`turn`, `kind`, `numbers`), or null. Reads only.
- `POST /api/tasks/due` — use the current operator message's `#due` grant
  through MCP. Provide the captured `turn` and `changes` with a task `id`
  and one or more of `due_date`, `resurface_on` (ISO dates) and
  `resurface_every_days` (whole days). An empty string clears a field. The
  agent's session is stamped by MCP. Only tasks named or created in the
  granting turn can be scheduled. The batch consumes the grant once and
  returns `{turn, changes}`. Each card's history records the granting turn.
- `POST /api/sudo/proposals` — MCP `task_control {op: "propose", changes}` stores a
  pending batch for this chat and returns a numbered summary and an ID.
  The tool stamps the chat project and full captured session reference.
  Each row has `task`, `field`, `from`, `to` and `reason`. The operator
  approves the batch with a message containing only `#sudo` as the next
  captured operator turn in that session. Capture records the originating
  session on each eligible turn. Repeating a pending proposal returns
  the same ID. A different proposal waits for the operator's next message.
  Codex approval requires a verifiable rollout. Claude Code approval
  requires the session's own transcript. If capture cannot verify the
  session, approve from a verified chat.
- `GET /api/sudo/capture?agent_id=&project=&session_id=&capture_root=&capture_turn=` — settles
  and reads the approval from that chat and session. Previous values are checked under
  the task lock. The reply includes the entire outcome and names stale
  rows when any value changed. A different data root gets 409.
- `GET /api/undo/candidates?agent_id=` — `#undo` (undolib.py): this chat's live
  `#undo` request (`said`: the operator's words) and the entries it could mean,
  numbered, this chat's first. 409 when the chat has no `#undo` request. The MCP
  tool `undo_find` reads it. A bare `#undo` after an applied `#sudo`
  returns `sudo_batch` with the numbered reverse edits and both values.
- `POST /api/undo/propose` — the entries the operator chose. Body: `agent_id`,
  `ids`. Answers `confirm`, the text the agent shows, ending with the reply that
  confirms (`#undo-yes`). Archives nothing. 409 without a live request.
- `POST /api/undo/apply` — archives the proposal, only when the operator's next
  message after it carries `#undo-yes`; any other next message cancels the
  request (409). Body: `agent_id`. A rule, skill, artifact or prompt takes its
  `archived` status; a vision, problem or entry point gets `archived_at` and
  leaves the list reads (`?include_archived=1` reads it) and the sets written
  into AGENTS.md; a task gets `archived_at`. A confirmed `sudo_batch`
  reverses the entire edit set together, with a stale-value check.
- `POST /api/undo/restore` — brings one archived entry back with the status it
  had. Body: `id`, `agent_id?`.
- `GET /api/undo` — every `#undo` request (`undo.csv`): `state` open · proposed ·
  done · cancelled, the proposal, the turns and what was archived.
- `GET /api/tasks/{task_id}/done` — the task's stretches of the chat, each from
  its first message to the `#done`: `turns`, `chats`, `minutes`, `first`,
  `done_at`; and `reopened` when it left done after.
- `GET /api/marks?project=` — the ★ in force: agents, tasks and messages marked
  important, newest first, each with what it points at (`task`, `agent`).
  Adopts any new `#important` tag in the chats first. A task's star is its
  `remember` field, the board's ☆.
- `POST /api/marks` — star one thing by hand. Body: `kind` ∈ agent · task ·
  message, `target` (agent id, task id, or `<agent_id>#<turn>`), `project?`,
  `agent_id?`, `session_id?`, `turn?`, `excerpt?`. The operator's only.
- `POST /api/marks/unmark` — body: `kind`, `target`. Answers: `removed`.
- `GET /api/scans/page?limit=` — the scans page in one answer: every scan with
  its text, its file entry (`file`: metadata and the annotated `paths`) and
  the id of its architecture form, plus `architecture` rows and `agents`.
- `GET /api/scans/material?project=&agent_id=&cwd=` — MCP `scan_material`: what a
  scan is written from (`scanlib.py`). The window is the asking agent's
  own: the commits this chat made since this agent's last scan of the
  project (by the capture hook's stamps) and what is not committed. Another
  agent's commits in the same repository are counted apart
  (`others_commits_n`); a chat the hook never stamped gets the project's
  commits since the last scan, and `window` says which. Answers: `window`,
  `last_scan`, `repo`, `commits`, `commits_n`, `files` with line counts,
  `uncommitted`, `touched` and `changed` (the files this chat's tools
  changed, git or no git; without git they are the count), the `counters`
  (`files_n`, `lines_add`, `lines_del`, `decisions_n`) already counted,
  `instructions` for the scan, its file entry and its architecture form,
  and `next`. A scan may describe work not committed yet: writing one stores
  what was uncommitted (`scan_marks.json`), and commits made right after
  that hold only those files come back under `already_described`, outside
  the counters.

### Hook parity

Every command of the contract gets a `[slightly-parallel] #<command> — …` notice from
the capture hook, naming the skill and the first tool: the kept tags,
`#evidence` with its task, and `_COMMANDS` for the rest (`#scan`, `#page`,
`#map`, `#architecture`, `#task`, `#now`, `#decision`, `#standup`, `#prompt`,
`#problem solved`, `#core-new`, `#core-note`, `#core`, `#core-off`, `#mute`). The hook also keeps small copies of server facts — the
task id pattern, the standup claim time, setting defaults, kept-tag routes,
whether a standup is owed. `tests/test_hook_parity.py` holds each copy equal
to its original, so a contract that gains a command the hook does not know
fails the suite.

---

## Prompts

Two different things share the word. **Contract parts** are the files under
`prompts/contract/` that compose `SLIGHTLY-PARALLEL.md`. The **library** is the
operator's own prompts, harvested from messages tagged `#prompt`.

Contract parts, addressed by `key`: `contract` is the whole contract,
`contract.<part>` one of its parts (`contract.task`, …), `agents-block` the
AGENTS.md template. `merkhet` and `merkhet.<part>` — the keys before the
product was renamed — still answer, as the same records, and a data root
that kept its versions under `prompts/merkhet*/` keeps using those folders.

- `GET /api/prompts` — every prompt file with its size, whether it differs
  from the original, and its label. Answers: `files`.
- `GET /api/prompts/{key}` — the live text plus the version list, newest
  first.
- `POST /api/prompts/{key}` — replace the live file (for a part, its body).
  Body: `text`, `note`, `enabled`. The content it replaces is kept.
- `POST /api/prompts/{key}/restore` — body: `version` (`"original"` or a
  version id).
- `GET /api/prompts/{key}/versions/{vid}` — one kept version, read-only.
  Answers: `key`, `id`, `text`.

A contract part may carry `brief:` in its frontmatter: the composed contract
then shows the brief, and the whole body reaches an agent through the tool
and the MCP prompt. The scan, file-entry and architecture parts do.

The library:

- `GET /api/prompt-library` — the library newest first, each row with its
  use count, `preview` (the first 400 characters) and `text` (the whole
  current wording). Harvests on the way past.
- `POST /api/prompt-library` — write one by hand. Body: `title`, `text`,
  `tags`, `project`.
- `GET /api/prompt-library/{prompt_id}` — one prompt: every version, the
  notes on each, and where it was used.
- `POST /api/prompt-library/{prompt_id}/update` — the row's own fields, not
  its text. Body: `title`, `tags`, `status`, `marks`.
- `POST /api/prompt-library/{prompt_id}/version` — a rewrite kept beside the
  ones before it. Body: `text`, `note`.
- `POST /api/prompt-library/{prompt_id}/versions/{n}/rating` — judge one
  wording. Body: `task_success`, `regression`, `intervention`, `score`,
  `note`.
- `POST /api/prompt-library/{prompt_id}/runs/{session_id}/{turn}` — judge
  one run, same body.
- `GET /api/prompt-library/candidates?min_sends=` — messages sent again and
  again that were never filed. Answers: `candidates`, `min_sends`.
- `POST /api/prompt-library/candidates/{cluster}/keep` — file one: the
  newest wording becomes version 1, the sends stay behind it.
- `GET /api/prompt-library/marks` — every send of every prompt, by chat
  then turn, for any chat reader. Answers: `marks`.

The judgments are also a lens: `GET /api/prompt-runs`,
`GET /api/prompt-runs/{id}`, `POST /api/prompt-runs`,
`POST /api/prompt-runs/{item_id}/update`.

The `prompt` lens itself (`POST /api/prompts`,
`POST /api/prompts/{item_id}/update`) writes the harvested rows. Read the harvested rows at
`GET /api/prompt-library` and `GET /api/prompt-library/{prompt_id}`. The
Settings prompt files use `GET /api/prompts` and `GET /api/prompts/{key}`.

---

## Operator-only admin

Setup, settings, backups and the operator's own surfaces. The MCP gate does
not apply here because agents never call these.

### Setup

- `GET /api/projects/folders` — `{folders: {project: absolute path}, data_root}`,
  read from `integrations.csv`. The pages show a path the way the agent wrote
  it, relative to the project folder; copying it gives the absolute path,
  joined in the frontend (`lib/paths.tsx`: `ProjectFolder` gives a page its
  project's folder, `useFolder` reads it however deep, `absolutePath` joins
  the two and leaves a path that is already absolute, a home path, a URL or
  prose alone).


- `GET /api/setup/info` — everything the Setup page needs. Answers:
  `data_root`, `app_root`, `api_url`, `contract_path`, `contract_exists`,
  `data_projects`, `integrations`, `adapters`, `codex`, `tools_installed`,
  `computer` (start at login and the shortcut: each `on` and its `paths`;
  `system`; `sandbox`).
  Codex status has `state` (`installed`, `foreign`, `absent` or
  `unreadable`) and `config` (the file path). An unreadable file also has
  an `error` naming it.
  Each row of `integrations` has `tools` (which tools record into this
  server's data folder) and `hooks_not_setups`: per tool, the hooks in the
  folder that run Slightly Parallel's capture script and are not this
  server's Setup's — `file`, `edited` (a line changed by hand),
  `elsewhere` (Setup's line for another data folder) and `unreadable`
  (why Setup cannot read the file at all; empty when it can). Setup
  leaves all three as they are.
- `GET /api/setup/storage-safety` — reports `sync` (detected client and root,
  or null) and `conflicts` (paths of possible sync conflict copies).
- `POST /api/setup/data-root` — switch the data root: persisted to `.env`
  and hot-swapped in the running app. Body: `path` and optional `allow_sync`.
  A detected sync folder answers 409 with `sync` and an available `local`
  default unless `allow_sync` is true. Success returns `data_root`,
  `env_file`, `restart_required`.
- `POST /api/setup/integrate` — write or refresh the integration block in a
  target project. Body: `project_code`, `project_dir`, `notes`, `dry_run`,
  `write_agents`, `write_claude_bridge`, `write_claude_hooks`,
  `write_codex_hooks`, `write_codex_tool_approvals`, `write_mcp`, `write_opencode_plugin`,
  `write_opencode_watch_ignores` (strict JSON boolean, default false; requires
  `write_opencode_plugin: true`; writes OpenCode `watcher.ignore` exclusions
  only on explicit `true`, returning 422 before any writes on a non-boolean,
  missing plugin flag, or invalid `opencode.json`), `autostart`,
  `shortcut` (true turns it on; false leaves it as it is). Answers:
  `project_code`, `project_dir`, `dry_run`, `results`, and optional
  `opencode_watch_offer` (`worktrees`, `file`, `action`, `patterns`, `content`)
  when `write_opencode_plugin` is true, `write_opencode_watch_ignores` is false,
  the project has nested working folders under `.worktrees/`, and default
  exclusions are missing from `opencode.json`.
  The Setup page selects `write_codex_tool_approvals` by default. The API
  requires an explicit boolean `true` together with `write_codex_hooks: true`
  to add approvals. Omitting the field or sending `false` preserves existing
  permissions. Codex uses its global configuration across projects. Setup
  adds `approval_mode = "approve"` for each missing SP tool, including team
  tools, and keeps existing tool settings. A later integration can add new
  tools. The config result includes a notice if Setup cannot safely add
  approvals. `GET /api/setup/info` reports `codex.tools_allowed` as true
  when every SP tool has approval, false otherwise, or null for an unreadable file.
  In the hooks files of Claude Code, Codex, Cursor and Antigravity, Setup
  replaces only a line it wrote itself. It knows its own by the whole
  line: the interpreter, the capture script in a checkout's
  `scripts/hooks`, its flags in Setup's order, nothing before or after
  (`|| exit 0` for sh, `& … ; exit 0` for PowerShell), and
  `--data-root` naming this server's data folder letter for letter.
  Every earlier Setup wrote this form, so a line from a checkout that has
  since moved is updated in place and no second one is added. Setup's
  line for another data folder (a second installation wired to the same
  project, or this one before its data folder was changed) stays as it
  is and Setup adds its own beside it: each records into its own folder.
  A line that runs that script and is not in Setup's form was changed by
  hand: the request answers 409 before any write, in a dry run too, and
  the message names the file and the line and says to put it back or
  delete it. The same holds for Setup's line put by hand where Setup
  does not put it: under an event Setup does not write for the tool, or
  in a handler with other keys than Setup's. Any other program's hook
  stays beside Setup's, also when it only mentions the script's name.
  `tools` in `GET /api/setup/info`, this request and disconnect walk one
  list — tool, event, handler as Setup writes it — so a tool is shown as
  recording exactly when disconnect would take a line out. The three
  also read a hooks file one way: as UTF-8, past a byte-order mark, which
  is written back as it was. A file Setup cannot walk (not JSON, not an
  object, the hooks not an object, an event of Setup's not a list) is
  refused with one reason by all three: 422 here, `unreadable` in
  `hooks_not_setups`, and `hooks: "unreadable"` with the reason in
  `hooks_left` on disconnect, which leaves the file as it is. A key that
  is absent is nothing for every tool. An explicit JSON `null` for the
  hooks or for one event's entries reads as each file always did: as
  nothing in Claude Code's, Codex's and Cursor's file (the install fills
  it in, disconnect changes nothing), as a file Setup cannot walk in
  Antigravity's, whose group is Setup's own.
- `POST /api/setup/computer` — start at login and the shortcut on this
  computer (Settings › On this computer). Body: `autostart` and/or
  `shortcut`, each true or false. Answers: `changed` (the files written or
  removed), `computer`. A test server (`SP_SANDBOX=1`) answers 409.
- `POST /api/setup/codex` — install or remove the global Codex notify hook.
  If legacy Codex notify cannot load `project_dir.py`, it skips the turn
  and logs a capture error without the turn text.
  Body: `action`, `dry_run`. Answers: `action`, `file`, `file_action`,
  `line`, `status`. This route and integration with `write_codex_hooks`
  return 422 when they read an unreadable Codex config. The error names
  the file. Setup changes and removes only a `notify` it wrote itself. It
  knows its own by the exact command, four words: the interpreter, the
  full path of a checkout's `scripts/hooks/codex-capture.py`,
  `--data-root`, and this server's data folder, letter for letter as
  Setup writes it. The interpreter goes with the path: `python3` beside a
  POSIX path; beside a Windows path `python`, or the same checkout's
  `backend\.venv\Scripts\python.exe`. A path through `..` is not
  Setup's. Every earlier Setup wrote this form, so install replaces a
  line left by a checkout that has since moved. The same form for another
  data folder is not this server's: it is another installation's, or
  this one's from before Setup changed its data folder, and the line
  cannot tell which. Any other value is another program's, also when one
  of its arguments names that script. When Codex's top-level `notify` is
  not this server's, install answers 409 and writes nothing; the message
  names the file, says what stands there without repeating its
  arguments, and gives the line to put in by hand. Remove leaves it byte
  for byte. The status then is `foreign`, with `other_data_folder: true`
  for Setup's form with another folder. The status, the removal and the
  install give one answer: `installed` is shown exactly when remove would
  take a `notify` out. Setup writes a bare key, so Setup's words under a
  key written in quotes are someone's line (`foreign`, 409 on install,
  left by remove), and a `notify` under Setup's MCP table, however the
  table's header is written (a quoted name, a sub-table, an array of
  tables), is that table's key and never Setup's. A `notify` Setup did not write
  under a table stays as typed through install and remove; Codex does
  not run it. Blank lines go only with Setup's own line, where removing
  it would leave them doubled; the spacing of the rest of the file is
  not tidied, and every line keeps its own ending (Setup's lines take
  the file's). Setup's MCP table (`[mcp_servers.slightly-parallel]`) is
  replaced or removed only while it holds nothing but the keys Setup
  writes (`command`, `args`, `env`); with any other key in it, however
  the key is written, or a `notify` anywhere in it, the table is left as
  it stands (`kept`). One check runs before every write of this file: the
  parsed old and new configs may differ only in a top-level `notify` that
  is this server's and in that table, and every other line must be the
  same bytes in the same order; otherwise the route answers 422 with the
  reason and writes nothing.
  No edit changes anything in the config besides Setup's `notify` and
  Setup's MCP server (a `[table]` header or `notify =` line inside a
  user's multi-line string is not Setup's): install places `notify` at
  the first top-level position that preserves the rest of the config and
  returns 422, writing nothing, only when none does; remove likewise
  returns 422, writing nothing, when Setup's `notify` cannot be removed
  without altering other settings; an MCP block that
  cannot be edited in place (such as a quoted table name or sub-table) is
  left untouched (`kept` on install and Re-wire; remove drops only
  `notify`). Setup serializes its own writes and rereads the config
  immediately before every replace attempt, including Windows retries.
  If that check finds a readable config changed, the route returns 409.
  An external edit between the last check and the atomic replacement
  can still be overwritten. A conflict during Re-wire can occur after
  project hook files have already been written.
- `POST /api/setup/forget` — disconnect: drop the registry row and undo
  every file Setup wrote. Body: `project_code`, `path`. Answers:
  `forgotten`, `path`, `agents_md`, `claude_md`, `hooks`, `hooks_left`, `sets`.
  Only this server's hook lines go: `hooks_left` names, per tool, a hook
  left in place because it was changed by hand (`edited`) or is another
  data folder's (`elsewhere`), with its `file`.
  `claude_md: "preserved"` means an `@AGENTS.md` import remains, for example in a project connected before Setup added markers.
  Disconnect preserves a pre-existing `CLAUDE.md`, including an empty one.
- `POST /api/setup/delete-data` — archive everything Slightly Parallel holds for a
  project into `.trash/`. Body: `project_code`, `confirm` (must repeat the
  code). Holds the membership ledger's lock from its check to the trash.
  Refused (409, writing nothing) while the project holds the chat of an
  agent that is a member of other projects: `detail` names them, `held` is
  `[{agent_id, also_in}]`, the projects each chat can move to
  (`POST /api/agents/{agent_id}/move-chat`). Members from elsewhere get a
  `leave` row, value `project deleted`; the answer lists them in `left`.
  `GET /api/setup/info`'s `data_projects` carry the same `held` per project.

### Settings, preferences, doctor

- `GET /api/settings?environment=` — the full schema, grouped, with current
  values; the page renders from it. Also includes `server_log_limit` (`known`,
  `days`, `max_mb`, `source`, `reason`); when `known` is false, the two
  `storage.server_log_*` specs carry `value: null`, `unknown: true`, and
  `unknown_reason` instead of a default number.
- `POST /api/settings` — body: `values`, e.g.
  `{"agent.contract_refresh_turns": 30}`. Answers: `saved`, `values`.
- `GET /api/prefs` — the UI's own preferences.
- `POST /api/prefs` — body: `values`; merge, and a null value deletes the
  key. Answers: `saved`, `total`.
- `GET /api/doctor` — fsck for the data root, read-only: every CSV's
  structure (ragged rows, blank and duplicate ids), every row against the
  reader that consumes it, every `md_ref`, and vocabulary drift in
  filtered-on fields. Answers: `ok`, `issues`, `errors`, `warnings`,
  `checked`, `truncated`, `generated_at`.

### Sets and integration

A set is a named list of rules written into a project's `AGENTS.md` as a
block, and kept current.

- `GET /api/sets?kind=` — saved sets in the order they were made.
- `POST /api/sets` — body: `name`, `kind`, `items?`; names may repeat, the
  id is minted.
- `POST /api/sets/{set_id}/update` — body: `name?`, `items?`; items replace
  the list, in the order given.
- `POST /api/sets/{set_id}/delete` — the set is forgotten; its entries are
  not touched. Answers: `deleted`.
- `GET /api/sets/{set_id}/integrations` — where this set was written.
- `POST /api/sets/{set_id}/integrate` — body: `project`, `dry_run?`.
  Answers: `action`, `file`, `content`, `previous`, `words`, `dry_run`.
- `POST /api/sets/{set_id}/integrate/remove` — body: `project`. Answers:
  `action`, `file`.
- `GET /api/integrations` — where every set was written, and whether each
  block is still current. Answers: `integrations`.
- `GET /api/integrations/targets` — the projects a set can be written into.
  Answers: `targets`.
- `GET /api/integrations/all-rules` — the built-in set: which rules, the
  exact block, and each project's copy. Answers: `items`, `content`, `words`,
  `projects`.
- `POST /api/integrations/all-rules/sync` — write it into every project now,
  for a copy changed by hand. Answers: `results`.

### Git backup

The server can copy every branch of a connected project's git repository,
unfinished ones too, into a bare repository inside the data folder — its
subfolder `git-backup` — every `mirror.every_minutes`. The setting
`mirror.folder` (a full path) keeps the copies elsewhere; the variable
`SP_MIRROR_ROOT` goes before it. The data's backups do not hold the copies
and a restore leaves them as they are. The setting `mirror.enabled` (off by default) is the
answer for every project; a project may have an answer of its own, on or off,
and then that one counts. The working repository is only read. A copy belongs
to one repository: its folder is named after the repository's folder with a
short id of its place, so a project connected to another repository gets
another copy and the earlier one stays.

- `GET /api/mirror` — `enabled` (the setting), `every_minutes`, `root` (the
  folder of the copies), `root_source` (`data folder`, `setting` or
  `SP_MIRROR_ROOT`), `root_error` (why that folder cannot be used; empty when
  it can), `default_root`, `kept_days`, `stale_seconds`, `general`,
  `total_bytes`, and:
  - `mirrors`: one row for each repository's copy, with `members` — every
    project connected to that repository, each with `project`, `own` (its
    own answer, or null when it follows the setting) and `on` (what it asks
    for) — `copied` (whether the copy is made: any of them is on), `source`,
    `mirror`, `exists`, `ok_at`, `behind_seconds` (null before the first
    good copy), `error` (the last turn's, empty after a good one), `branches`,
    `bytes`, and `kept` — the versions that left their branch (deleted,
    renamed or rebuilt), each with `ref`, `branch`, `sha`, `kept_at`,
    `days_left`, `alive_as` (branches that still hold that version) and
    the way back: `restore_argv`, two git commands as argument lists (exact
    on every system), and `restore`, the same two as lines to paste into the
    shell `restore_shell` names — `sh` on Linux and macOS, `powershell` on
    Windows (in single quotes; cmd.exe is not served, it expands `%NAME%`
    inside any quotes). The first takes the version from the copy, the
    second makes the new branch `restored/<branch>-<when>`. An existing
    branch is never moved; git refuses the second when that name is taken.
    `refused` says why no copy may be made at that place (inside the
    repository it copies, among the records of the data folder), empty when
    it may. `current` and `why` say whether the copy is known to be current, as a
    deletion would ask it, and if not, why: a turn that is running or did
    not finish, no good turn yet, one more than `stale_seconds` old, a last
    turn that failed, a clock that went back, another repository's copy.
  - `former`: the copies no connected folder points at any more, each with
    `source`, `mirror`, `bytes`, `ok_at` and `kept`. Nothing is copied into
    them; they are not removed.
  - `missing_folders`: connected folders that are not on the disk, each with
    `project`, `folder`, `on` and `own`.
- `POST /api/mirror/projects/{project}` — the project's own answer. Body:
  `enabled` — true, false, or null to follow the setting again. The
  operator's to set. Answers as `GET /api/mirror`. Turning a project off stops
  its copies (unless another project of the same repository is on); the copy
  already made stays.

### Backups

Every backup endpoint requires the operator’s authenticated page.

- `GET /api/backup` — the ladder, the archives and the clock, plus
  `root_source` (`SP_BACKUP_ROOT`, `setting`, `sibling`, or `data folder`),
  `root_error` (non-empty when the backup folder is unusable or an existing
  sibling folder cannot be read), and `former` (list of `{path, count, bytes}`
  for default locations that are no longer active and still hold archives).
  Each archive has a `sidecar_state` (`ok`, `missing`, or `unreadable`).
  Archives with an unknown pin state stay listed and are kept by rotation with
  the reason `backup pin unknown`; an archive whose trial restore is running
  is kept with the reason `on trial`.
- `POST /api/backup/run` — take one now. Body: `kind` (`manual` | `auto`),
  `label`.
- `POST /api/backup/reveal` — open the backup folder in the file manager.
  Body: `name`. Answers: `opened`, `path`, `detail`.
- `GET /api/backup/{name}/download` — the archive itself, for the operator’s
  authenticated page. The response is not cached. Unpacking a new
  archive by hand yields a single `sp-data/` folder. Restore also reads
  older wrappers named after the original data folder. A legacy wrapper
  named `diagnostics` in any letter case can contain ordinary data.
  Restore refuses an empty or snapshots-only diagnostics folder. It omits
  capture files from a mixed diagnostics wrapper and keeps the local snapshots.
  Add `?metadata=true` to download the matching `<name>.json` with the
  original checksum and file count. Keep both downloads together when
  transferring a backup to another data folder.
- `POST /api/backup/{name}/trial` — a trial restore: verify, then unpack into
  a temporary folder and read it as the dashboard would (every file loads,
  the data check finds no error, each ledger's rows all readable). Answers
  `ok`, `problems`, `counts`, `seconds`; kept as the last check. Runs after
  every automatic backup.
- `GET /api/backup/checked` — the last trial restore (`checked`, or null).
- `POST /api/backup/{name}/verify` — re-hash it and read its table of
  contents; a backup counts as good only after a check.
- `POST /api/backup/{name}/restore` — put it back over the live data root.
  Body: `confirm`.
- `POST /api/backup/{name}/pin` — body: `pinned`; exempt from rotation.
  Returns 409 when the metadata or original checksum is unavailable.
  Answers: `archive`, `state`.
- `POST /api/backup/{name}/delete` — answers: `deleted`, `state`.

### Calendar, milestones and time

- `GET /api/calendar?project=&from=&to=` — everything dated on a project for
  a range of days, inclusive. `project` is one code, a comma list or `all`.
  Answers: `project`, `projects`, `from`, `to`, `today`, `days`, `tasks`,
  `entries`, `milestones`, `sprints`, `sessions`. Each day in `days` holds
  its counts and `hours_min`, the minutes logged; `hours_by_project` splits
  them by project code (`{code: minutes}`, only codes with time, summing to
  `hours_min` exactly). Each task carries its ISO dates (`created`, `due`,
  `planned`, `resurface`, `done`) and `resurface_every_days`: the days it
  comes back after once done, `null` when it does not repeat.
- `GET /api/calendar/entries?project=` — the operator's own dates.
- `POST /api/calendar/entries` — body: `project`, `kind`, `date`, `title`,
  `time?`, `end_date?`, `end_time?`, `body?`, `actor?`. Answers: `entry`.
- `POST /api/calendar/entries/{entry_id}/update` — any of `kind`, `date`,
  `time`, `end_date`, `end_time`, `title`, `body`. Answers: `entry`.
- `POST /api/calendar/entries/{entry_id}/delete` — answers: `deleted`.
- `GET /api/milestones?project=` — the outcomes tasks feed.
- `POST /api/milestones` — body: `project`, `title`, `outcome?`, `check?`,
  `target_date?`, `status?`, `tasks?`, `position?`, `actor?`. Answers:
  `milestone`.
- `POST /api/milestones/{milestone_id}/update` — any of `title`, `outcome`,
  `check`, `target_date`, `reached_date`, `status`, `position`.
- `POST /api/milestones/{milestone_id}/tasks` — body: `add?`, `remove?`,
  `actor?`; a task serves one milestone at a time. Answers: `milestone`.
- `POST /api/milestones/{milestone_id}/delete` — answers: `deleted`.
- `POST /api/time/start` — open a running entry; several may run at once,
  one per block. Body: `project`, `sprint_id`, `goal_id`, `note`,
  `share_pct`, `actor`, `task_id`. Entries the auto-timer writes carry
  `source: auto`; their share is the top-up above the manual timers.
  `started_at`, `ended_at` and `paused_at` are local ISO times with their
  UTC offset (`2026-11-01T01:30:00-07:00`); a time sent without one is
  read as local and stored with it. Rows from before the offset are given
  it once at start (`time-offsets-migration-<stamp>/` in the backup folder
  holds the file as it was).
- `POST /api/time/{entry_id}/pause` — hold the clock without closing.
- `POST /api/time/{entry_id}/resume` — bank the paused stretch, count again.
- `POST /api/time/{entry_id}/stop` — close it and freeze the duration.
  Body: `note`.
- `POST /api/time/{entry_id}/delete` — remove it outright. Answers: `deleted`.
- `GET /api/time/running` — every open timer, across all projects.
- `GET /api/time/summary?project=&task_id=` — attributed minutes for today,
  the last seven days, and per block; `task_id` narrows it to one task.
  `per_project_min` gives `{today, week}` for each project with time in the
  last seven days, by the same rule as `today_min` and `week_min` (today by
  the row's date, the week by its start, today always inside the week), and
  rounded so that the projects add up to those two totals exactly.
  `agent_work=true` adds `today_agent_min`.
- `GET /api/time/auto` — the smart timer: idle seconds and where they are read
  from (`idle_source`), the away settings, each project's mode
  (`remind`/`auto`/`manual`), `default_mode` for a project without one (`auto`
  unless changed in Settings), the auto spans counting now, the away notices,
  and `signals`: the last beat per project (`source`, `task_id`, `sec_ago`).
- `POST /api/time/auto/beat` — `{project, task_id?, source?}`: a page says
  someone is working on this project now (sent every 20 s while there is
  input, and at once on the first input after a quiet spell). `source`:
  `page` (default) or `window` (the terminal window, the tab in front).
- `POST /api/time/auto/mode` — `{project, mode}`.
- `POST /api/time/auto/away/{entry_id}` — `{action}`: `count` (the away stretch
  counts after all), `resume`, `stop`, `dismiss`.
- `GET /api/time/auto/break` — a break the operator took: `on`, and while
  it lasts `since`, `sec`, `project`, `note`, `paused` (manual timers it
  paused) and `closed` (auto spans it closed); `today`: today's breaks
  (`from`, `to`, `sec`, `project`, `note`, `resumed`).
- `POST /api/time/auto/break` — `{on: true, project?, note?}` starts a break:
  the smart timer's open auto spans close and count nothing while it lasts,
  whatever beats arrive; every running manual timer pauses. `project` holds
  one project only (empty: all). `{on: false, note?}` ends it: the manual
  timers it paused resume, only those still paused from its start; the
  note stays with the break. Either again changes nothing. Kept in
  `timer/break.json`, so a restart keeps a break under way. The terminal
  window's «Перерыв» / «Готово» send it.
- `GET /api/time/sport?day=YYYY-MM-DD` — exercise definitions, settings, today's entries (newest first),
  last entry per exercise, last exercise, and activity units by calendar date for seven days (`units_by_day`)
  and 28 days (`units_history`). Both include days with zero activity.
  The default day is the server's local date. Per-exercise statistics give today, seven days,
  best single set and best day through this date, in repetitions, seconds or kilometres.
  Repetition exercises also give `volume_today` and `volume_week` (sum of reps × known total kg), and
  `best_load` (heaviest known kg, then most reps at that load). They are null if no relevant load was known.
  Set `progress=true` for a per-exercise `progress` map. Each row contains eight calendar weeks (Monday start,
  current week through the requested date), the best set on each recorded day in that window and a flag
  for days that strictly beat a preceding all-time best. It gives the all-time best now, the all-time best
  as of one calendar month earlier, the last record date and consecutive exercise days through today or yesterday.
  The weekly change compares the latest two weeks; absent data or a zero baseline gives null.
  The latest entry selects the comparable measure. Unweighted sets use reps, holds use seconds, and weighted
  sets use estimated one-rep max in kg (load × (1 + reps / 30)). Known total body plus extra, extra alone
  and external weight use separate series. Weekly volume is reps, hold seconds, known kg × reps, or run km.
  For a run the weekly measure is total km and its pace is total minutes / total km. The daily best is longest run distance.
- `POST /api/time/sport/exercises` creates an exercise (an optional `request_id` makes retries idempotent). `POST /api/time/sport/exercises/{id}`
  replaces its definition. Fields are `name`, `group`, `input_kind` (reps, duration, distance_time),
  `weight_kind` (bodyweight, weight_only, none), `rate` (units per rep, minute or km),
  optional `hidden` and `daily_goal` (reps, seconds or km). Recorded sets retain their units and weight.
- `POST /api/time/sport/settings` updates optional `body_weight` (kg) and/or `daily_goal` (activity units).
  A null clears that setting. Body weight is optional. A logged set keeps the body weight known at entry time.
- `POST /api/time/sport/entries` takes `exercise` (id), `values` (e.g. `"10, 10, 10"`, `"1:00, 0:45"`,
  or minutes for a run), `weight` (optional extra kg for bodyweight, required kg for weight_only), and `km` for a run.
  Weight never changes activity units. Older `bodyweight_plus` exercises and sets are read as `bodyweight`
  and retain their recorded weights. The next write saves the canonical name.
  A repeated `request_id` returns the previously recorded group. `DELETE /api/time/sport/entries/{id}`
  removes a group. The journal is kept in `timer/sport-log.json`.
- `GET /api/time/health-days?days=28` returns `{days: [...]}` with up to the
  latest 1–366 recorded local dates in ascending order. Missing dates have
  no observations. The terminal starts reporting with this version.
- `POST /api/time/health-days` accepts one local ISO `date`, whole nonnegative
  `green_min`, `yellow_min`, `red_min`, `longest_min`, `stretch_min` (total observed stretch minutes),
  `stretches`, `breaks`,
  `break_min`, `actions` (counts keyed by stretch, water, eat, far or walk),
  and optional `action_events` (unique event ID lists keyed by the same
  health actions for post-upgrade discrete marks, where each action's count
  is at least its `action_events` length and any excess represents pre-upgrade
  un-ID'd baseline marks).
  A stretch crossing midnight contributes its minutes to each day. Breaks
  are recorded on completion. Windows sending `breaks_version: 2` count
  breaks of up to three hours within a single local date. Longer or
  overnight absences still reset the work stretch. The first version-2
  report for a day replaces its old break counters. Later writes merge
  by maximum within the same version. Older windows cannot restore the
  unfiltered counts. The dashboard shows pending legacy break totals as
  unknown until a window reports the filtered day. The terminal sends changed counters every
  five minutes and on break, action and day-rollover transitions. Under the timer
  lock, the server merges continuous counters and any un-ID'd legacy action baselines
  by maximum, adds the union of discrete `action_events` across windows (so
  upgrading a window without new actions leaves its count unchanged while
  independent post-upgrade marks across windows add up and retries stay idempotent),
  and atomically writes `timer/health-days.json`. The response is the merged day
  without internal event IDs.
- `GET /api/time/reminders` — the terminal window's title-row timer and
  alarm: `timer` (`end` in ms since the epoch or null, `min`, `label`) and
  `alarm` (`at` HH:MM, `on`, `next` in ms, `label`). They only remind; they
  never touch work time. Which mode the title row shows and the call's
  sound are window preferences, not kept here.
- `POST /api/time/reminders` — a partial change of `timer` and `alarm`,
  with `seen` (`{timer: end, alarm: next}`, the moments the window saw):
  while they are still so the change is applied, else nothing changes;
  `applied` says which, beside the state as it now is. So an answer from a
  window that missed another's «OK» cannot start a stopped timer again. A
  wrong value or another field is refused whole (422). Kept in
  `timer/reminders.json` (not `modes.json`, the projects' timer modes),
  read and written like `break.json` (a file that cannot be read answers
  409 and is never overwritten), so a running timer or alarm survives a
  restart; the window works out what is left from the stored moments.
- The entries themselves are the `time-entries` lens (see **Entries**).

### Cores

The program's core elements the operator keeps in view (`corelib.py`,
`routers/cores.py`): a capability, a feature, a store, a part of the interface, each with
its story. Three ledgers at the data root: `cores.csv`, `core_notes.csv`,
`core_links.csv`. Who writes: anyone makes a core and adds a note (the
operator's `#core-new` and `#core-note` run through the agent); an agent's
`auto` note needs tracking on; approving, tracking, changing and ordering
are the operator's.

- `GET /api/cores?project=` — every core of the project, in view first,
  tracked first, by position: `name`, `type`, `reason`, `status` (view |
  off), `tracking {on, until, days_left, expired}`, `notes_n`, `pending_n`
  (notes awaiting approval), `last_note`, `tasks_n`, `open_n`, `anchors`,
  `grid` (30 days: `{day, story, nearby}`). Also `types`.
- `GET /api/cores/timeline?project=&days=` — the cores over the last `days`
  days (7–120, default 30), one lane each: per ISO day the `notes` (yours and
  agents', with `approved`), the linked tasks `made` and `done`, the `commits`
  of those tasks and the `nearby` commits in the core's files that no linked
  task made; `tracking_spans`; `totals`. Above them `standups` by day and the
  project's release tags (`v…`) as `releases`.
- `GET /api/cores/tasks?project=` — task id → the cores in view it belongs to
  (`id`, `name`, `type`), for the board's cards.
- `GET /api/cores/map?project=` — the current map's rows, each with the cores
  that claim it and how: `linked` (a map link you set), `files` (an anchor of
  the core under the row's path), `tasks` (two or more linked tasks changed
  files under it); the cores with their row counts; `unclaimed`.
- `GET /api/tasks/{task_id}/cores` — the cores the task belongs to.
- `POST /api/tasks/{task_id}/cores` — operator only: `{cores: [id …]}` sets
  them; links missing are added, the others removed.
- `POST /api/cores` — body: `project`, `name` (≤ 60), `type` (capability ·
  feature · interface · store · integration · internals · workflow · experiment),
  `reason?`, `text` (the operator's message, kept as the founding note),
  `comment?`, `anchors?` (file or `file:symbol` paths), `task_id?`,
  `actor|agent_id`. The same name in view answers 200 with `existing: true`.
  Answers: `core`.
- `GET /api/cores/{core_id}` — the core with `notes` (oldest first, each with
  `author`, `kind` founding | note | auto, `text`, `comment`, `approved`),
  `links`, `tasks` (with status), `files` and `commits_n` of the linked
  tasks, `events` (created, tracking on and off, out of view and back), `commits` (every commit
  of the linked tasks: `how` signed · linked · chat, `agent`, `tasks`, `files`), `agents`
  (who worked on it: `tasks`, `commits`, `notes`, `turns`, `sessions`, `last_at`), `nearby` (commits that touched an anchor's file — by path, not by
  sense), `grid`.
- `POST /api/cores/{core_id}/notes` — body: `text?`, `comment?`, `kind?`
  (note | auto), `task_id?`, `actor|agent_id`. The operator's note is
  approved as written; an agent's waits. `auto` from an agent with tracking
  off is refused (422). A task named is linked. Answers: `note`, `core`.
- `POST /api/cores/{core_id}/notes/{note_id}/approve` — operator only: the
  author and the words stay, `approved_at` and `approved_by` are set.
- `POST /api/cores/{core_id}/links` — body: `kind` (task · anchor · map ·
  release · vision · decision · message), `target`, `note?`; or `{remove:
  link_id}` (operator). A target twice is one link (`existing: true`).
- `POST /api/cores/{core_id}/update` — operator only: any of `name`, `type`,
  `reason`, `position`, `status` (view | off).
- `POST /api/cores/{core_id}/tracking` — operator only: `{on, span?: day |
  week, until?: YYYY-MM-DD}`; on with neither is tracking with no end.
  Answers: `core`, `tracking`.
- `POST /api/cores/{core_id}/off` — out of view (`#core-off`, run by the
  agent once the operator confirmed); the story and the links stay.

### Entry points

The outside of a project: a topic the operator opens and comes back to
(`entrypointlib.py`, `routers/entrypoints.py`). The kept `#entrypoint` row is
its record (versions under `kept_versions/`); beside it four ledgers:
`entrypoint_ways.csv` (ways in), `entrypoint_stops.csv` (where it stopped),
`entrypoint_shots.csv` (screenshots, files under `entrypoint_shots/<ep>/`),
`task_topics.csv` (a task's topic, one row per task). `state` is active ·
paused · dead; a row with none reads it from `status` (closed → paused), and
a `status` changed since through `/update` wins (closed → paused, open → active).
`#entrypoint` (with a name, a description or nothing, in any chat of a
project) makes nothing when it is seen: it is kept as a pending command in
`entrypoint_commands.csv` until the operator chooses the topic
(`entrypointask.py`). The agent asks (`POST /api/entrypoints/ask`): the
server finds at most three topics of the chat's project — by the message's
words, by what this chat wrote on (commands, versions, stops, ways in,
shots), by the topics of the tasks named in this chat, one from each in
turn — and a last line for a new topic, and keeps the numbered list in
`entrypoint_asks.csv`. The operator's next message chooses
(`POST /api/entrypoints/answer`): an existing topic opens a new version of
its record, written by that chat's agent (a name written beside its number
becomes its name, a named topic renamed too); the new-topic line makes the topic then, from the command's
message, its id the command's. Only the exact name of one named topic
(equal once case and punctuation are out; the head of the line before a
colon or a dash counts) opens a version at once, without the question.
Commands: `how` pending · name · chosen · new · dropped, `chosen_at` (the
chat that chose last writes the record); `asked` was written before
2026-11-15 only. The chat of each version is in `entrypoint_versions.csv`;
each change of a topic's name (who, when, the old name and the new, the
command whose answer gave it) in `entrypoint_names.csv`.
Who writes: the operator everything; an agent, through the MCP tools, a stop,
a way in (added, or changed when an agent wrote it), a shot and a task's
topic, on a topic of its own chat's project (a chat with no recorded project
writes nothing). Every write checks the shape
first and a refusal writes nothing.

- `GET /api/entrypoints/desk?project=` — every topic (all projects when
  empty): `name`, `title` (the first sentence of the record's What; with no
  record, the message's first line: what an unnamed topic is shown by), `state`, `no_project`,
  `home`, `what` (the record's What, first paragraph), `has_record`,
  `versions`, `ways`, `stops` (the last five) and `stops_n`, `shots` (oldest
  first, each with `src`), `open_tasks`, `chats`, `last_at`. Also `projects`.
- `GET /api/entrypoints/similar?project=&text=` — the topics like `text`
  (`similar`: `id`, `name`, `state`, `score`) and `next`: the line for an
  agent's offer. Writes nothing.
- `GET /api/entrypoints/{ep_id}/context` — `stops` (every message of where it
  stopped, newest first); `chats` (oldest first: `id`,
  `name`, `tool`, `session_ref`, `cwd`, `first`, `last`, `messages` and
  `turns` — the topic's turns of that chat, each once: the #entrypoint turn,
  turns where the operator named a task of the topic, #done stretches, turns
  where a stop or a shot was written — `origin`, `did`, `tail`, `commits`,
  `live`, `from` (handoff or branch, from a chat of this thread), `waiting`
  and `waiting_text`); `open` (every open task) and `done` tasks (done with
  `report` and `chat`); `decisions`, `made`
  (artifacts and Publish cards) made in those turns; `commits` (each once)
  and `files` (summed over those commits), with `commits_n`, `files_n`;
  `spend` (`tokens`, `dollars`, `by_chat`) over those turns; `tasks_n`,
  `tasks_truncated` (over 40 done tasks; the newest 40 are read); `briefing`. Only the topic's project:
  a chat or task of another project never enters.
- `GET /api/entrypoints/{ep_id}/briefing` — `{text}`: what Copy to agent gives:
  the topic, the record's What, the ways in, then the record's Where, How,
  State and Next (every section whole, as written; nothing is cut), where it
  stopped, the open tasks, Resume and the rest.
- `GET /api/entrypoints/{ep_id}/ports` — `ways`: `{id, port, up, why}` per way
  in. A TCP connect on this computer only (localhost on 127.0.0.1 and ::1);
  a host that is not a loopback name or address is never connected to
  (`up: null`); at most a second for all.
- `GET /api/entrypoints/{id}/command` — what an `#entrypoint` opened, by the
  id the hook named (a topic's own id answers its last command): `id` (the
  topic; "" while pending), `command`, `name`, `project`, `opened` (new,
  version, pending: the operator has not chosen, or nothing: their answer
  chose none), `writer` (the chat that writes the record), `versions`,
  `record` (as it is) and `next` (what to write). Reads only; keeps a
  message typed a moment ago first.
- `POST /api/entrypoints/ask` — `{agent_id, id, name?}`: the question after
  the command `id`, typed in this chat. `name` is the agent's proposal for a
  new topic (≤ 80; without it, the head of the message). Answers `asked`,
  `command`, `rev`, `lines` (`{n, kind: topic · new, id, name, named, why:
  text · work · task, stop, stop_at}`), `lang` (en · ru: Russian when the
  command's message has Cyrillic, else the app's language, `sp-lang` in
  `ui_prefs.json`), `show` (the offer the agent gives exactly as it is, in
  `lang`: a heading, then per topic its number, name (or No name), state
  and project when another, the first paragraph of its What, its ways in,
  the last stop with its date and author, the last chat with its date, the
  open tasks and what choosing it does; the new topic; and how to answer,
  with the real numbers; with no candidate one line, `Start the topic «…»?
  Answer «yes» or give your own name.`) and `next`. Asked again before the operator
  answered, it replaces the list (`rev` + 1); 409 once they answered and the
  answer was not read, for another chat's command, in a helper chat, and
  for a command with no words and no `name`. A command already answered
  (or opened by its exact name) answers as `/command` with `asked: false`.
- `POST /api/entrypoints/answer` — `{agent_id, number, name?, id?}`: the
  operator answered. The server reads their next message after the
  question: a command in it chooses nothing and drops the command; a
  question chooses nothing yet (ask again); one number of the list chooses
  that line and `number` must be the same, the text beside it is a name (an
existing topic takes it, its old name written to `entrypoint_names.csv`);
  two numbers or one outside the list choose nothing (ask again); `yes`
  alone chooses the only line, `no` alone nothing; with one line, text
  without a number is the new topic's name when `number` is 1. `name` must
  be written in their message. Answers as `/command`, with `state` (chosen
  · question · unclear · dropped), `chosen` and `existing` (a retry: the
  same answer, nothing written). 409 when the numbers or the name do not
  match, or the operator has not answered yet; nothing is written. Agreement
  is read in English and Russian with softeners and signs (`да`, `думаю да`,
  `ok`, `I think so`, `+`, `👍`): it keeps the proposed name, and a name
  written with it (`yes, call it Review feed`) takes that one; a no with
  more words, or text that is neither a number nor a name, chooses nothing.
  `next` names the steps after the record, in order: the ways in
  (`entrypoint_way`), one stop (`entrypoint_stop`), a shot of each way that
  is up (`entrypoint_shot`, with the ways up now), the topic of the tasks
  this chat named (`task_control`, op `topic`, with their ids).
- `GET /api/entrypoints/asks?agent_id=` — every question with its lines and
  answer, newest first; reads only.
- `GET /api/entrypoints/shots/{shot_id}/file` — the screenshot.
- `POST /api/entrypoints/{ep_id}/stops` — `text` (≤ 1000), `task_id?` (a task
  of this topic). The same text by the same author for the same task is the
  same message (200, `existing`).
- `POST /api/entrypoints/{ep_id}/stops/{stop_id}/remove` — operator only.
- `POST /api/entrypoints/{ep_id}/ways` — `way: {name, kind (page · site · app ·
  file · folder · script · artifact), url?, path?, command?, folder?, port?,
  note?}`, `id?` to change one.
- `POST /api/entrypoints/{ep_id}/ways/{way_id}/remove` — operator only.
- `POST /api/entrypoints/{ep_id}/shots` — `way_id`, `data_base64` (PNG, JPEG,
  GIF or WebP, read from the bytes), `caption?`, `replaces?` (a shot of this
  topic, then out of the series).
- `POST /api/entrypoints/{ep_id}/state` — operator only: `state`.
- `POST /api/entrypoints/{ep_id}/name` — operator only: `name`, `home?`,
  `no_project?` (true or false). A changed name is written to
  `entrypoint_names.csv` (by the operator).
- `GET /api/tasks/{task_id}/topic` — the task's topic, or null.
- `POST /api/tasks/{task_id}/topic` — `entrypoint_id` ("" clears): a topic of
  the task's project. An agent not a member of the topic's project is
  refused first and alone, 403 like the gate; a topic of another project
  after it (422).

### Usage

The tokens agents used and how much of each plan is used (`usagelib.py`,
`routers/usage.py`). Read only; the hooks write the files, the server reads
them. Per chat `projects/<p>/chats/<agent>/usage.jsonl`, one line per API
message: `turn`, `at`, `id`, `tool`, `model`, `new` (read for the first
time, cache writes included), `cache_write`, `cache` (read again from
cache), `output` (thinking included), `thinking`, `ttl`, `helper` (the
helper agent's id, or ""), `effort` (the reasoning effort the reply ran
with: `none`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max`; ""
when the log does not say, and on every line written before 2026-11-11;
see the in-app Guide), `limit?`, `compacted?` (on the turn's first
line after a context compaction); the last line of an id wins. Account
wide `.usage/limits.jsonl` (one line per limits reading: `at`, `tool`,
`account` (12 hex characters naming the tool's config folder:
`CLAUDE_CONFIG_DIR` of the status line, else `~/.claude`; Codex's
`CODEX_HOME`, else `~/.codex`), `model` (the status line's `model.id`;
Codex: the rollout's current model, else ""), `session` (the session's
first 8 characters, Codex's last 8; for diagnosis), `five_hour` and
`seven_day` as `{used, resets_at, window_minutes?, seen?}`, `plan`,
`source`; read incrementally, only the bytes appended since). The limits
are the account's, whatever the model: the readings of one (tool, account)
are a series, and `model` and `session` are data. Claude Code: a window's
`seen` is when its session first showed that value (the status line keeps
it in the session's state file as `limits_seen`; an idle session's status
line sends its last reading again, with its old `seen`). A line is written
when a window was first shown by its session after the reading the series
holds (the same value too) or in the same second with another value. A
session's repeat — every window showing the value that session showed
before, decided by the status line from the session's own `limits_seen`,
not from the log — is never news: it goes in only as the heartbeat, marked
`"repeat": true`; such a line never competes for the value a window holds,
it keeps the reading fresh and serves a turn's `limit`. Codex: a line is
written when a window's `resets_at` is later than any written or its
`used` higher than the highest written for that `resets_at`; an equal or
lower reading of the same reset is skipped. Both: also when the plan
changed, or when the series' last line is older than 5 minutes (a
heartbeat). Not promised: a session opened before
this version (no `limits_seen` yet) may still resend an old value once.
Lines written before `account` existed read as `""`, one series of their
tool, given way to by any newer named one. And
`.usage/sessions/<tool>-<session>.json`: an open chat's context and prompt
cache, from Claude Code's status line. No money anywhere.

One meaning of the numbers: `new_output` is the MAIN agent's new + output
everywhere (totals, tools, models, chats, tasks, the line); helper agents
count into the turn that started them and are kept apart on every row as
`helpers {n, new_output, cache}`. Each message counts on its own day. A
model the tool did not name is `""`. A percentage is the nearest whole
number, a tie down; the ratio to the usual day is in tenths, a tie down; a
duration is floored (`1 h 5 min`, `1 d 13 h`). The cases are in
`testdata/usage/format-table.json`, which the Python and TypeScript tests
both read.

Test switch: with `SP_NOW=2026-11-01T14:48:00` (a local ISO moment) in the
server's environment every clock read of the usage code — the routes, the
turns of the sessions, the #usage block, the ETags' minute — uses that
moment. The golden root `testdata/usage/root` and its snapshots
`testdata/usage/expected/*` are read under it.

- `GET /api/usage?project=<code|all>&range=today|7d|30d` — the Usage page:
  `range`, `project`, `days` (YYMM-DD, oldest first), `limits` (as below),
  `usual` (`new_output`, `cache`, `share`, `days_used`: the median over
  the active days of the last 90 calendar days before today, at most the
  30 most recent; an even count takes the mean of the two middle days; the
  page and the block show "× your usual day" only from 3 days),
  `totals` (`new`, `output`, `cache`, `cache_write`, `thinking`,
  `rebuilt`, `new_output`, `share`, `turns`, `cost_usd`, `cost`,
  `unpriced`, `chats`, `helpers {n, new_output, cache}`; `new` holds
  `rebuilt`: an estimate of old context written to the cache again;
  `cost_usd` the row at API prices with the helpers, `cost {new, rebuilt,
  warm, output, helpers}` the same by kind, `unpriced` the tokens of
  models with no price), `keep_alive` (token, cost and turn subtotals for
  captured ping turns in the same project and date range),
  `by_cause` (`cause` expired | model | other, `rebuilt`, `cost_usd`,
  `events`: rebuilds over 20k tokens, `chats`),
  `analysis` (backend usageanalysis.py; Claude Code's own replies only,
  since the 5-hour window is Claude Code's: other tools' replies, an
  OpenCode chat on a Claude model included, are left out of every part;
  a percent is of one 5-hour window, and null where no rate was measured.
  `window_now` — the 5-hour window open now: `used`, `resets_at`,
  `read_at`, `pace_per_hour` over the last hour of readings, `runs_out_at`
  at that pace or `lasts`, `spent_usd` in the window so far; the page reads
  `used`, `resets_at`, `runs_out_at`, `lasts`. `units` — percent of the
  window per dollar at API prices, per model, measured over the last 30
  days in windows where one model made 85% of the dollars: `{models:
  [{model, pct_per_usd, low, high, windows, window_usd}], windows, mixed,
  days, fallback}`; `fallback` is the median over every window, used for
  a model with no window of its own (null with none); the server keeps
  `models` and `fallback` in `.usage/units.json` for the Stop hook's
  warnings. `mix` — where the range's use of the window went: `{total_pct,
  windows, helpers_n, parts: [{key, pct}]}`, `key` one of `helpers`,
  `resumes`, `rebuilds`, `over_500k`, `200k_500k`, `under_200k`, and
  `other` for a rest over 0.5; the parts do not overlap and each model is
  counted at its own rate. `prices` — what one occurrence of a pattern
  takes of the window, dearest first: `[{key, model?, each_pct, times,
  total_pct}]`, `key` one of `resume`, `helper`, `message` (per model,
  from 3 replies), `reply_over_500k`, `reply_200k_500k`,
  `reply_100k_200k`, `reply_under_100k`. `history` — the past 5-hour
  windows of the last 14 days, oldest first: `[{start, resets_at, peak,
  capped, usd, model, model_share}]` (`capped`: it reached 99%; `model` the
  one that made most of the dollars). `chats` — the 8 chats that took the
  most of the window, each model of a chat at its own rate, helpers
  included: `[{agent_id, title, model, pct, helpers_share, rebuilt_share,
  rebuilds, turns}]`. `resumes` — replies after a break over an hour that
  wrote the context again: `events, cost_usd, avg_context, avg_usd,
  window_pct, after_s, chats`. `context` — the main agent's replies by the
  size of the context they read: `{replies, bands: [{band, replies, share,
  cost_usd, usd_per_reply}]}`. The page reads `window_now`, `units`, `mix`
  and `prices`; the feed of insights reads `history`, `chats`, `resumes`
  and `prices`; the MCP `usage` tool gives all of it),   `api_prices` (`as_of`, `sources`, `models`: the newest price of the
  models in the range, dollars per million tokens, `missing`: models with
  none; a message is priced as of its own day), `by_tool` (`tool`, the same sums, `share`, `turns`, `helpers`
  and `models` with the same keys, `model` and `efforts` — `{effort: new
  input + output}` of the model's replies and its helpers', "" for the
  replies that named none; the parts add up to `new_output` plus the
  helpers' — which the page shows under the model's name when a reply named
  one), `chats` (top 40:
  `agent_id`, `project`, `title`, `tool`, `model` (the last the main agent
  used), `models` and `tools` (every one seen, helpers' included), the
  sums, `new_output`, `share`, `turns`, `helpers`, `helpers_n`,
  `task_id`), `chats_total` (before the cut), `tasks` (top 20: `id`,
  `title`, `project`, `status`, `done_at`, the sums, `new_output`,
  `share`, `helpers`, `chats`, `turns`, `models`, `tools`), `tasks_total`,
  `coverage` (`chats_recorded`; `chats_without_usage`: chats with an
  operator's turn in the range and nothing recorded; `chats_from_log`: of
  the chats recorded, those whose earlier turns were filled afterwards
  from the tool's own log (usagebackfill.py, meta.json `usage_backfill`);
  `unreadable`: notes —
  a file that could not be read, lines that were not JSON, lines without a
  time, bad limits lines). A turn belongs to one task at most: the task the
  operator named in that turn (a #now card first), else the #done stretch
  that holds it, else the task named last before it until a #done closes
  it; so the tasks never add up to more than the chats. ETag; the tag also
  follows the minute and the limits file.
- `GET /api/usage/limits` — `{limits: {tool: {five_hour, seven_day,
  read_at, read_at_text, age_min, stale, expired, plan, source, series,
  accounts_n, models_n}}, codex_poll: {found, exe, home, enabled,
  every_hours, last_attempt, last_success, next_attempt, cause,
  failures}}`. `codex_poll` is the background reading of Codex's limits
  (`codex app-server`, no chat, no tokens; settings `usage.codex_poll`,
  `usage.codex_poll_hours`): whether Codex is on this machine, when it
  was last read, and the cause when it could not be. Such a reading's
  `source` is `app-server`. `series` holds what each account holds,
  newest first: `[{account, model, five_hour, seven_day, read_at,
  read_at_text, age_min, stale, expired, plan, source, session}]` (`model`
  and `session` of the reading it was read at); the tool's own fields are
  the newest series entry's (what one reading answered before);
  `accounts_n` counts the accounts, `models_n` the models the series'
  lines named (information only). A series other than the newest whose
  every window passed its reset, or whose windows are all gone (below), is
  left out. Claude Code: a window holds
  the reading first shown last (its `seen`; a line written before `seen`
  existed takes its session's previous own time when it repeats that
  value, else its `at`) — a lower one too, and another `resets_at` too, as
  after a limit reset that came before the stored reset time. A session's
  repeat never displaces another session's line, it only refreshes its own
  held one; an older line written late never wins. Not promised: two
  different values first shown in the same second by two sessions —
  either may show until the next fresh reading. Codex: within one window —
  the same series, window and `resets_at` — the percentage never goes
  down, so a window holds its highest reading of its newest `resets_at`.
  `read_at` (and `age_min`, `stale`) is when the newest reading among the
  windows still shown was read, the 5-hour one's on a tie. A turn's `limit` is what the series of
  the newest reading from 30 minutes before the turn to a minute after
  held then, by the same rule. With several accounts the #usage block
  prints one part per account and the page one group per account, newest
  first, named `Claude Code · account 2403ec81`; with one account only the
  tool's name. A window is `{used,
  resets_at, in, expired, span_s, resets_text, expired_text}` or null when
  the tool did not give it, and also once the series' newest line no
  longer carries it (the tool stopped sending it) and its reset passed;
  an expired window is returned exactly when the series' newest line
  carries it: `used` is null when the reading had no number;
  `span_s` the window's length (Codex's `window_minutes`, else 18000 and
  604800); `in` the time to the reset (`1 h 52 min`, "" once passed);
  `resets_text` `16:40`, or `Thu 09:00` on another day and always for the
  weekly window; `expired`: the reset passed with no reading since, so the
  percentage no longer holds, and `expired_text` says so (`Reset at
  14:10. No reading since.`); `read_at_text` `14:40` (a weekday on another
  day); `stale`: older than 15 minutes. The page shows these strings as
  given.
- `POST /api/usage/limits/refresh` — the operator's page asks for
  Codex's limits now. `{refreshed: true}` at once, the reading runs in the
  background (the page reads the limits again a few seconds later);
  `{refreshed: false, why: "fresh"}` when the newest reading is younger
  than 15 minutes, `why: "absent"` when Codex is not on this machine. An
  agent's request is refused.
- `GET /api/usage/insights` — the feed of insights: `{items: [{id, at,
  kind, key, params, pinned, hidden_at}], hidden}`, pinned first, then
  newest first. Writes the day's messages first when the day has none: one
  ordinary message a day (`model`, `context`, `resume`, `helpers`, `chat`,
  `cheap`; the heaviest kind not shown in the last 7 days) and one `cap`
  for each 5-hour window that ran out in the last 3 days, at most two a day.
  Kept in `.usage/insights.json`; the texts are the page's. A file that
  cannot be read is never written over: the feed answers no items.
- `POST /api/usage/insights/{id}/pin` — `{pinned}`. `POST
  /api/usage/insights/{id}/hide` hides one. `POST /api/usage/insights/clear`
  hides every message that is not pinned. An agent's request is refused;
  409 when `.usage/insights.json` cannot be read (nothing is changed).
- `GET /api/usage/outcomes?project=<code|all>&range=today|7d|30d` defaults
  to all projects and today. It returns `{as_of, days, tasks, started_before,
  without_start}`. Each task whose first observed start falls in the range
  appears once, including tasks still open. Task rows include dated status
  events, counts of operator acceptances and reopenings, and models observed
  on turns linked to that task. `elapsed_seconds` runs from the start to the
  first operator acceptance, or to `as_of` if none was recorded.
  `started_before` counts earlier starts and `without_start` counts tasks
  whose first start could not be established.
- `GET /api/usage/subscriptions` returns `{prices: [...]}` from the local
  subscription history. Each row has a tool, account, plan, decimal amount
  as a string, three-letter currency code, period (`week`, `month`, or
  `year`), and an `effective_from` date.
- `POST /api/usage/subscriptions` saves terms from the operator's Usage
  page and returns the updated history. Send `{terms, previous}` with the
  row last read for the same tool, account and date, or null for a new
  date. Repeating a successful save is safe. A conflicting edit or unreadable
  history returns 409. Prices are stored in `.usage/subscription-prices.json`.
- `GET /api/usage/prices/material` — `{models_used, prices_now, as_of,
  pages, instructions}`: what an update of the API prices is written from
  (MCP `usage_prices_material`, the command #usage-price).
- `POST /api/usage/prices` — `{models: {model: {input, write_5m, write_1h,
  read, output, over_tokens?, over?}}, sources: [https url], note?}`: one
  update, appended to `.usage/api-prices.jsonl`. Answers `{at, changed,
  new_models, unchanged, warnings}`; a price outside 0–1000 is refused,
  and so is an `over` that is not an object (MCP `usage_prices_write`).
- `GET /api/usage/chat/{agent_id}?block=` — one chat: `agent_id`,
  `project`, `show` (the line after each reply is shown: the chat's
  `#usage-on`/`#usage-off`, else the setting `agent.usage_show`), `turns`
  (turn number → `{turn, at, tool, new, output, cache, cache_write,
  thinking, model, models, messages, ttl, helpers {n, new_output, cache},
  context_tokens, share, rebuild {cause, kind} | null, limit {five_hour?,
  seven_day?} | null, compacted, line}`). `line` is `→ 1.9k ↑ 512 ↓ (108k)`
  (new up, output down, cache in brackets) with its event words; `· 5-hour
  70%` when the 5-hour percentage as shown passed a ten. A rebuild is a
  turn whose first read of the cache fell below 20% of what the turn
  before left cached (its last message's cache + cache_write) while that
  was over 20k; the cause is Claude Code's own (within 2 minutes), else
  `cache expired: N min since the last turn` when the gap (rounded up)
  passed the last cache lifetime the chat asked for, else a model change,
  else `context compacted`, else `cause not recorded`. With `block=true`
  also `block`, the text `#usage` prints. 404 for an unknown chat or one
  with no chat folder. The tag follows the chat's usage, meta and
  status-line files, the limits and the settings. The turns of `GET
  /api/sessions/turns` and `GET /api/sessions/{id}` carry the same record
  as `usage`; their ETags follow the same files (`/api/sessions/turns` has
  one now, and reads each chat's usage once per request).

### The tour

- `GET /api/tour/scripts` — every saved script, in the operator's order.
- `POST /api/tour/scripts` — body: `script` (the whole thing, replacing any
  prior one). Answers: `saved`, `n`.
- `POST /api/tour/scripts/{script_id}/delete` — answers: `deleted`, `n`.
- `POST /api/tour/capture` — photograph the beats, one real page load each.
  Body: `beats`, `base` (a page on this computer; the studio sends its own
  address), `width`, `height`, `scale`, `color_scheme`, `reseed` (play the
  example project again first, about a minute). Every tour walks the example
  project, `shopfront`.
- `GET /api/tour/shots` — what has been photographed and where each subject
  sat. Answers: `shots`, `files`, `view`, `scale`, `at`.
- `GET /api/tour/shot/{name}` — one shot.

### Terminal

A real shell in Slightly Parallel's pages (termlib.py). Off until the operator
switches it on (setting `terminal.enabled`, one click in the drawer;
`SP_ENABLE_TERMINAL` forces it on). With tmux installed each terminal
runs on Slightly Parallel's own tmux socket and stays open after the page and the server close.
On Windows every terminal is plain: a ConPTY (pywinpty) the server holds,
running PowerShell 7, else Windows PowerShell, else cmd; it ends with the
server, the history routes below (tmux only) answer 409, and restore never
offers one.
Every route refuses a foreign `Origin` or a cross-site request.

- `GET /api/terminal/state` — `enabled`, `token` (only while on; the page
  passes it to the socket), `tmux`, `supported` (false only on Windows
  without the pywinpty package; the other routes then answer 501 saying what
  to install), `windows` (true on Windows: plain terminals only), and the
  settings: `keep`, `launch`, `agent`, `font_size`, `max_sessions`, and the `projects` a
  terminal may open in.
- `GET /api/terminal/sessions?project=` — every terminal: `id`, `label`,
  `kind` (shell · resume · start), `project`, `cwd`, `command`,
  `agent_id` (the agent the capture hook saw started in it), `task_id`, and
  its `state` — shell · working · waiting (an agent done answering: your
  turn) · running (another program, quiet) · ended · asleep · unknown (the
  foreground could not be observed). The foreground name is in `program`,
  and `counts` totals the known states.
  For up to five seconds after this server opens a plain terminal, a display
  read of a verified live PTY with no foreground observation may include
  `starting: true` alongside `state: "unknown"`. The label disappears when
  the foreground is observed or the deadline expires. Pass `fresh=true`
  for an action to bypass display caches and get the state without the label.
- `GET /api/terminal/resume/{agent_id}` — the folder where this chat would
  resume, the `command` it would run there (to the operator's pages only),
  and its `resume_revision`.
  The terminal confirmation sends `cwd` and `resume_revision`
  as `expected_cwd` and `resume_revision` when opening. A changed chat
  or destination returns 409. The shell checks the physical folder before
  running the command. Simultaneous resume requests for one chat reuse one
  terminal. A path containing a control character or line break returns 422.
- `POST /api/terminal/sessions` — open one: `kind`, `project`, and `cwd` ·
  `command` (shell), `agent` (resume: its chat's resume command, reused
  when already open), `task_id` (start: the agent of setting
  `terminal.agent` with the task as its first message). The operator's.
  503 when the disk stayed busy for 20 seconds. `detail` says whether to send it
  again, or that the command may have run: then check what it did first.
  At `terminal.max_sessions` (default 32, range 1–256, 0 for unlimited), returns 429 with
  `detail`, `count`, `limit`, `maximum`, `requested` (label, project and
  kind), and `sessions` in activity order.
  Each session has its project, agent id, creation time and last activity
  (Unix seconds or null), plus `attached` and `running`. The
  `attachment_known` and `foreground_known` flags indicate whether the
  attachment and foreground program checks answered.
- `GET /api/terminal/limit` — the live count, limit, terminal process-tree
  RSS in bytes (total, available and used RAM with totals by agent kind),
  plus the live sessions with last attach, activity index, and RSS. An
  unreadable host memory sample leaves total and available RAM null.
- `GET /api/terminal/usage` — memory and CPU per live terminal (asleep and
  ended ones are not listed), heaviest memory first. Each of `sessions` has
  `id`, `label`, `project`, `agent_id` ("" for a tab that is no agent's),
  `role`, `state` (as `/api/terminal/sessions` names it), `memory_bytes`,
  `cpu_pct` and `procs_n`. `memory_bytes` is the RSS of the terminal's process
  tree read now, the same number `/api/terminal/limit` gives (null when no
  process of it could be read). `cpu_pct` is the tree's CPU as a percent of
  the whole machine from the system monitor's last process scan (every 30 s
  by default): this route reads no CPU itself. It is null for every row while
  the monitor is off (always on a sandbox server), stopped, or has not
  finished its second scan, and for a terminal none of whose processes that
  scan saw (one opened since): unknown, not 0. A process started after the
  scan adds nothing; one ended since is in no tree. `procs_n` counts the tree's processes now.
  A terminal started from inside another one is its own tree, never counted
  in both. `measured_at` is when the memory was read, `cpu_measured_at` the
  scan's time (null without CPU), and `server` is the server's own
  `{self_rss, self_cpu, measured_at}` from the monitor's last sample, or null.
  Unix seconds throughout. The tree starts from the tmux pane's shell, or from
  the pid this server holds for a plain terminal (Windows, or no tmux).
  Operator pages only, `Cache-Control: no-store`; nothing is written and no
  tmux command changes anything.
- `GET /api/terminal/sessions/{sid}/excerpts` — the first and last captured
  operator messages or tmux history lines. Returns `kind`, `first`, and `last`.
  Both reads leave the session and its history untouched.
- `GET /api/terminal/drafts` — `{drafts}` lists saved drafts by `id` (terminal ID
  for the copy a tab still holds, with `copy` naming that very text, or `lossy-<sid>-<ms>-<hex4>` for a copy moved
  out of the tab's way, with `terminal_id`, `lossy` (`false` for a complete
  text), and `restored`) and `agent_id`. Includes
  `force_delivery_notice: {agent_id, minutes}` once when force draft delivery
  has run for the first time and has not yet been dismissed. A draft can remain
  after its terminal closes.
- `GET /api/terminal/drafts/{sid}` — `{text}` gives the saved draft verbatim
  (accepts exact terminal IDs and `lossy-*` recovery IDs).
- `POST /api/terminal/drafts/{sid}/restore` — put the saved text back into a
  verified idle tmux composer. Returns `{restored: true}` after confirmation,
  or `409` with the saved copy available for recovery.
- `POST /api/terminal/drafts/{sid}/dismiss` — delete one saved or best-effort
  draft recovery copy by ID; for the copy a tab still holds the body gives its
  `copy`. Returns `{dismissed: true}`, or `409` while the draft is being moved
  out or brought back, or when the tab holds another draft by then. After a
  restart SP puts no draft back by itself: its copy stays the tab's until it is
  restored, dismissed, or moved among the saved drafts for the next one.
- `POST /api/terminal/drafts/force-notice/dismiss` — permanently dismiss the
  one-time force-delivery notice. Returns `{dismissed: true}`. All five routes
  require the operator's page and send `Cache-Control: no-store`.
- `GET /api/terminal/sessions/{sid}/input-line` — the line the cursor stands
  on (`line`), the cursor's column (`x`), `wrapped` (that line continues the
  one above: a long input wrapped), and `idle_shell`: the pane's shell
  process has no child (no command, script, server or background job).
  `readable` is false for a plain (non-tmux) terminal. Operator pages only;
  reads only. «Close unneeded» calls a terminal empty only from these. The
  terminal list also carries `idle_shell` for a shell at its prompt, from one
  scan of the process table per listing.
- `POST /api/terminal/sessions/{sid}/type` — `{text, enter}`: type into it.
- `GET /api/terminal/sessions/{sid}/pos` — where the pane stands in its
  history: `history`, `scroll`, `rows`, `cursor`. The page anchors a
  clicked row to an absolute line with it. tmux terminals only.
- `POST /api/terminal/sessions/{sid}/capture` — text out of the terminal,
  wrapped lines joined: `{mode: "screen"}` the visible screen,
  `{mode: "last"}` everything since the last Enter that crossed the
  socket, `{mode: "range", from, to}` the lines between two absolute
  ids. At most 20 000 lines (`truncated` says when). `{mode: "selection"}`
  asks tmux to send its active selection as an explicit clipboard copy.
  It returns `copied: false` when there is no selection. tmux only.
- `POST /api/terminal/sessions/{sid}/diagnostics` — operator cookie required.
  Takes the browser snapshot (`capturedAt`, `xterm`, `dom`, `scrollLayer`).
  Saves it with the current pane, PTY sizes and ANSI screen under
  `diagnostics/` in the data folder. Returns the local file `path` and
  `owner_only`. On Windows the file inherits the folder's permissions.
  The top-level `diagnostics` name is reserved in any letter case. Backups
  omit it, and restoring an archive keeps the local folder.
- `POST /api/terminal/sessions/{sid}/open` — `{path, line?, col?}`: open a
  path the terminal printed in the operator's editor (Settings › Terminal ›
  Open printed paths in; `auto` takes the first installed). A relative path
  resolves where the shell stands now. 404 when there is no such file, 409
  when no editor is chosen or installed. `GET …/state` names it as `editor`.
- `POST /api/terminal/sessions/{sid}/bottom` — leave the pane's scrolled-up
  copy mode; answers the new position.
- `POST /api/terminal/sessions/{sid}/rename` — `{label}`.
- `POST /api/terminal/sessions/{sid}/close` — end it (tmux too).
  When supplied, `expected` contains `{state, program, agent_id, idle_shell}` from a fresh
  read. A mismatch returns 409 and leaves the terminal open. 503 when the disk
  stayed busy for 20 seconds: send the close again. If that answers 409, read the
  terminal's state anew and close with it.
  Closing an ended tmux tab this way requires evidence that its panes ended or its session is gone.
  When `from_limit: true`, an active terminal or one whose state could
  not be checked requires `confirmed: true`. Without confirmation the
  route returns 409.
- `POST /api/terminal/sessions/{sid}/sleep` — stop what runs in it and keep
  its row (`state: asleep`, `wake`: what it will run): a chat's agent is
  resumed on waking, a server (`role: server`) runs its command again, a
  plain shell comes back empty. Its profile can change its working folder.
  A confirmed wake of an empty tmux shell reports `observed_cwd` when it
  can read the live pane. A confirmed agent command checks its physical
  working folder before it runs.
- `POST /api/terminal/sessions/{sid}/resume-agent` resumes the tab’s
  `remembered_agent` directly in tmux. Send `{actor: "operator", agent}`.
  The route waits briefly for a starting login shell to become observable.
  An occupied or unverified pane, a running agent, or a changed owner
  returns 409. A successful launch
  returns `{status: "restored" | "waiting", reason}` after checking the pane.
- `POST /api/terminal/sessions/{sid}/wake` — bring it back under the same id.
  The agent menu sends `expected_agent` and the sleeping row's `wake_revision`
  and resolved `wake_cwd` (as `expected_cwd`). A changed owner, wake command
  or folder returns 409.
  With `{shell: true}`, open an ended terminal with an empty shell and keep its
  original command for a later wake. A sleeping terminal refuses this mode with
  409. `GET …/state` advertises support as `open_shell`.
  A terminal's `role` is `chat`, `server` or `shell` (sent on opening, else
  worked out from its kind).
- `GET /api/terminal/services` — the Codex control socket and saved
  server-role tabs. Each item has `id`, `label`, `kind` (`codex` or `server`),
  `state` (`up` or `down`) and a `reason` code. The socket item reports
  `terminal_fallback` when delivery can try a supported live tab. The check
  opens a WebSocket over the existing Unix socket and starts no processes.
  A server tab reports whether a service process is running in its foreground process group.
  A failed restore can include `error`.
- `GET /api/terminal/restore` — `needed` and the `sessions` that ended
  without being closed or put to sleep because their tmux server is gone (a
  restart of the computer), each with the `wake` command it would run.
  `POST /api/terminal/restore` — `{ids?}`: bring them back; `results` holds
  `id`, `label`, `ok`, `status`, `error`, `command` per terminal. A lost
  server tab runs its saved command in the same directory without a shell
  startup profile. A verified process reports `restored`; an exited
  command reports `failed` and stays available to retry. After verification,
  Restore requires confirmation from tmux before reporting that a tab stopped.
- `GET /api/terminal/groups` — custom workspaces and tab groups: `id`, `name`,
  `color` (1–8), and `project` for groups inside a project.
  `POST /api/terminal/groups` `{name, color?, project?, tabs?}` makes one.
  With `project` and `tabs`, it adds the selected terminals on creation.
  `POST /api/terminal/groups/{gid}` `{name?, color?}` changes it,
  `POST /api/terminal/groups/{gid}/remove` removes it (its terminals return
  to their projects). `POST /api/terminal/sessions/{sid}/group` `{group}`
  moves a terminal into a group, `""` back to its project; `group` is also
  accepted on opening.
- `POST /api/terminal/groups/move` — `{project, group, tabs}` assigns a
  selection to a tab group in its project. An empty `group` clears their
  memberships. The whole selection must belong to the project.
- `POST /api/terminal/typing` — `{sid, keys}`: the operator typed that many
  keys into a terminal since the last report (the window sends it; the text
  is never sent). `GET /api/terminal/typing?day=YYYY-MM-DD` — `minutes` per
  project in which the operator typed, and `total`.
- `GET /api/terminal/tabs` — what the window's tab strip shows, per terminal
  id: `title` (the title its program set, OSC 0/2, as tmux keeps it; `""`
  for plain terminals and programs that set none), `agent_id` and `chat`
  (`null`, or `name`, `tool`, `tasks_done`, `tasks_all` — tasks named in
  its turns —, `branches` — `branch` links from it and the chats it
  started, helpers left out —, `ctx_pct`, `ctx_size`, `ctx_at` — Claude
  Code's context from its status line, `null` when not known —, `rhythm`:
  `period_min` (60) and `periods`, the last six clock hours oldest first,
  the last the hour now running, each `start`, `end`, `msgs` — the
  operator's messages and the agent's answers, from the turn stamps —,
  `commits` — the chat's repository, signed `Agent:` by it, or unsigned and
  naming one of its tasks or listed in its own turn stamps —, `tasks` — its
  tasks moved to done —, `tokens` — the main agent's new input + output; the
  tab's six dots). A background worker refreshes `rhythm`.
  The field is absent until its first result and the previous result
  stays visible while a refresh is running.
- `GET /api/terminal/agents` — `agents: {claude, codex, opencode}`: which of
  them this computer has (the "+" menu offers only those).
- `GET /api/terminal/resumable?project=` — `chats`: the newest chats of the
  project (at most 12) that a terminal can resume and no open terminal
  holds: `agent_id`, `name`, `tool`, `last_active`.
- `GET /api/terminal/project-agents?project=` — the window's «Agents» tab:
  `days` (14) and `agents`, every chat of the project,
  helpers left out, newest first: `agent_id`, `name` (a Codex chat's is its
  latest thread name in `$CODEX_HOME/session_index.jsonl`; `""` when
  none is known), `tool`, `resumable`
  (its tool and session are recorded; a Codex chat with no `terminal` in
  its meta still is), `last_active` (epoch seconds or `null`), `turns_7d`,
  `times` — the epoch seconds of the operator's turns of the last `days`
  days, oldest first, from the derived `turn_prints` table. The page
  computes its activity index from them. Operator pages only; read-only.
- `GET /api/terminal/project-agents/{agent_id}/preview` — `first`, `last`
  (each at most 3 messages: `turn`, `at`, `role` `user`/`agent`, `text`
  clipped to 600 characters) and `more`: the chat's first and last
  messages, read from the two ends of its chat.md only, each byte once, at
  most 8 MiB in all. `last` is never empty while the chat has a message
  `first` does not show: when the end is all pings they stand in, and when
  the last message alone is longer than the window its end stands in with
  `role` `""`, `turn` `null` and text starting with «…». 404 for an
  unknown agent. Operator pages only; read-only.
- `GET /api/terminal/branch/{agent_id}` — `command`, `project`, `cwd`,
  `name`: the command that opens a copy of the chat from where it stands
  (`claude -r <session> --fork-session`, `codex fork <session>`); 422 for a
  tool that cannot.
- `WS /ws/terminal/{id}?token=&project=&cols=&rows=` — the screen. Not an
  HTTP route and not in the OpenAPI document. Closed with 4000 when the
  terminal ended, 4500 when its shell did not start (the reason says why),
  or 1011 when a data frame could not be written to the PTY in full.

Add `input_ready=1` to receive a text frame `{"type":"terminal-ready"}`
after the server authenticates and attaches that socket. PTY output stays
binary. The page pauses typing and pasting until attachment is confirmed.
An older server confirms attachment by sending its first PTY output. If
that terminal stays quiet, the page keeps input paused and suggests
restarting SP. Input attempted during the pause is neither counted nor sent.

On one open, healthy socket, accepted input frames reach the PTY in
order. Automatic delivery gives them priority and skips submission while
the operator has pending input. Across simultaneous views, including an
HTTP `/type` request and a WebSocket, either writer may go first.

A socket close, a dying view or a server restart can lose input in
flight, as with a plain terminal. The server tries each frame only on
its original view and keeps it in memory for that attempt. This applies
to Enter too. A failed or uncertain PTY write is logged without the
contents of the frame. An uncertain write may have typed part of the
frame.

The terminal log (`backend/termlog.py`): how the terminal works, for
finding its bugs and slowdowns. Counts, sizes and times only — never what
was typed, pasted or printed. Kept under `<data root>/terminal/log/`.

- `POST /api/terminal/log` — a page's batch: `{page, rows, events}`. `rows`
  are minute counters (at most 20), `events` the Full stream as
  `[t_ms, kind, sid, a, b]` (at most 20 000); 2 MB at most. A wrong batch is
  refused whole (422) and writes nothing. Answers the mode in force
  (`mode`, `setting`, `full_until`) and how much was `kept`. Every page of the
  application sends it, not only one with a terminal. A row's `routes` holds
  counters for each page by its pattern (`/agent/:id`): `active_ms`, `frames`,
  `frames_over_50`, `frames_over_200`, `frame_max_ms`, `longtasks`,
  `longtask_ms`, `longtask_max_ms`. Its `api` holds the requests of each route of
  this API: `n`, `ms` and `max` until the answer began, `failed`. The names in
  both come from closed lists, the application's pages and this server's
  routes; anything else is `other`. `terminal: false` marks a page that never
  had a terminal: the summary below leaves it out.
- `GET /api/terminal/log/mode` · `POST /api/terminal/log/mode`
  `{mode: off|light|full, hours?}` — read or switch it; Full turns back to
  Light after `hours` (2 by default, at most 24). The operator's.
- `GET /api/terminal/log/summary?day=YYYY-MM-DD` — a day for the Monitor:
  `totals` (frames, p50/p95/max, slow frames, stalls, errors, reconnects,
  findings, bytes), `hours` (24), `findings` (newest first), `by_kind`,
  `scroll` and `paste` paths, `mem`, `server` (tmux calls per command,
  writes, sends), `files`, `days` kept.
- `GET /api/terminal/log/report` — one JSON file for a bug report: versions,
  system, the terminal settings, today's and yesterday's rows, the last hour
  of the full log. When crash recovery refuses to truncate an oversized or
  unverified log tail (leaving committed rows intact), `POST /api/terminal/log`,
  `summary` and `report` include an optional `error` string.

---

## MCP

`GET /api/schema` (version 2) is the whole write contract, machine-readable:
every lens, the `scan` lens included, with its `fields` (columns with enums
inlined, and the named text fields with what each holds), `text_fields` in
order, `headline`, what is `required`, what is `mutable`, and which fields
the server stamps. `architecture` holds the form's groups, types and ops.
`tools` lists the MCP tools as `[{name, summary}]`; the pages and the
refusal text read the list from there.

`GET /api/whoami?cwd=…` resolves the chat identity the capture hook
breadcrumbs per working directory, so local tools stamp `agent_id` and
`project` instead of asking the model to copy them. Answers: `agent_id`,
`project`, `session_id`, `age_min`, `identity_source`, and the chat's
projects: `home` (where a write that names no project goes), `members`,
`level` (task rights, 1–3); for a helper chat (such as a subagent), also
`helper: true`, `helper_kind`, and `helper_of`.

The Antigravity CLI / IDE adapter sends `tool=antigravity`, its process
ancestry (`pids`), and when present in MCP `_meta`, its `conversation`
(`antigravity.google/conversation_id`). A named `conversation` resolves
directly (including subagents recorded as helpers without breadcrumbs; an
uncaptured conversation returns 404). Without `conversation`, Antigravity
resolves by process breadcrumbs while ignoring helper chats, and returns
409 when no single non-helper chat can be identified.

Agents write in their member projects only. Every agent
write, through the MCP or over HTTP with `agents.mcp_only` off, is checked at
the gate: a body's `project` and every code in `projects` must be one of the
agent's projects, and a write on a task by its id (`/api/tasks/{id}/…`) must
be on a task of one; otherwise 403 with one line — «agent cc-… is not a
member of X; its projects: A, B. The operator adds it on the agent card» (or
«…; this task is X's. …»). An agent Slightly Parallel has no chat of is
refused with 403 on every agent write, a project named or not. Identity in
an agent's body besides `agent_id`/`actor` is 422 (see «Identity in an
agent's body» above). A `project` that is not text, or `projects` that is not text or a
list of texts, is 422. Writes on other rows by id (`update_entry`, notes,
publishing cards, topics) check the row's project the same way. The MCP
create tools (`write_entry`, `note_write`, `core_new`, `map_write`,
`architecture_page`) take an optional `project` (else the home) and answer
with `where`: «dc_… → X», «tk_… → X · lane ui»; standups stay in the home.

Both exist for the MCP translator (`python -m backend.mcp`): a stateless
stdio process that builds its tools from `/api/schema` and forwards every
call to this API with `X-SP-Via: mcp`. It never touches the CSVs, so
the one write authority keeps its locks and its gates. Agents write through
these tools only; the POST routes in this document are what the tools and
the operator's pages call. By purpose:

- entries: `write_entry {lens, fields}`, `update_entry {lens, id, changes}`
- tasks: `task_read` (the board, or one task whole), `task` (create · start ·
  update · done · park), `task_control` (batch · propose · substage · after_done ·
  evidence · due · commits · move · topic · story; op `help` lists the fields)
- kept messages: `interpret`, `skill_draft`, `artifact_write`
- entries made by mistake: `undo_find`, `undo_propose`, `undo_apply`,
  `undo_restore` (after the operator's `#undo` and `#undo-yes`)
- the Storyboard: `doc_version` (the finished text of a document whose
  pack the operator gave)
- what an entry is written from: `scan_material`, `standup_material`
  (and `standup_postpone`), `architecture_material`, `map_material`
- the architecture: `architecture_status`, `architecture_page`, `map_write`
- messages between agents: `message {to, text, reply_to?}`, `messages`
  (the inbox; reading marks read)
- a program's translator (Programs above) serves `whoami`, `messages` and
  `message {reply_to, text, to?}` only
- readers: `search`, `project`, `deck`, `doctor`, `usage` (the `#usage`
  text for this chat and the Usage page's numbers; from a chat the hook
  never saw, `block` is "" and the summary is the project asked, else all)

It also serves the contract, the schema, active rules and health as MCP
resources, and every command of the contract as an MCP prompt, built from
the contract's `command:` lines. A wrong field name or a wrong vocabulary
value is refused inside the translator, with the names or values the lens
does take, before any request exists. When the server is down at startup the
translator waits for it on the first call instead of exiting.

Setup wires the translator into every observed project: `.mcp.json` (Claude
Code), with the Cursor hooks `.cursor/mcp.json` (the same shape, the file
Cursor reads), with the Antigravity hooks `.agents/mcp_config.json` (with the
project directory and `SP_MCP_TOOL=antigravity`), and, with the OpenCode plugin, `opencode.json`; the Codex entry
(`[mcp_servers.slightly-parallel]`) goes into `~/.codex/config.toml` with the notify
hook. Existing servers in those files are kept.

---

## Storage

```
data_root/
├── <entity>.csv                  # index rows, append-only through the API
├── <entity>_details/*.md         # the detail documents md_ref points at
├── snapshots/                    # what each scan checkpointed
├── kept_versions/<id>.md         # interpretations of kept entries, versioned
├── task_events.csv               # append-only task history
├── task_notes.csv                # story notes on tasks
├── task_participants.csv         # who works on a task, one row per change
├── task_evidence.csv             # the agent-done loop's evidence
├── task_links.csv                # blocks · relates · parent
├── story_requests.csv            # press-release requests (sr_)
├── story_images.csv + task_story/<task>/   # images with a piece, and the prompts sent
├── calendar_entries.csv          # the operator's dates (ce_)
├── milestones.csv + milestone_tasks.csv    # outcomes (ms_) and their tasks (mt_)
├── architecture.csv              # the log of what each scan changed
├── integrations.csv              # where each set was written
├── boards.json · sets.json       # multi-project boards, rule sets
├── examples.json                 # which example entries are in or out
├── agent_links/                  # the hand-drawn links between lanes
├── standup_state.json · scan_marks.json    # claims, postponements, uncommitted marks
├── programs/                     # programs.csv (keys' hashes) and log.csv (every program call)
└── projects/<code>/
    ├── architecture/vNNN.md      # the architecture page, in versions
    ├── map/vNNN.json             # the map of the program, in versions
    ├── artifacts/<name>/         # the folders agents wrote for #artifact
    ├── log.md                    # the project's own notes
    └── chats/<agent>/            # meta.json + chat.md per agent chat
```

CSV ingestion is **header-aware**: the backend reads each file's actual
header and maps legacy column names (`date` → `created_date`, `goal_id` ↔
`related_goal_id`) onto one canonical schema, synthesising missing columns.
An older data root loads without conversion.

---

Checked against /openapi.json on 2026-11-20: 391 routes, 0 missing, 0 stale.
Re-run it with `backend/.venv/bin/python scripts/check_api_doc.py`. The 391
is route shapes: `/api/tasks/{item_id}` and `/api/tasks/{task_id}` are one
shape, as are `/api/prompts/{item_id}` and `/api/prompts/{key}`.

### Agent roles

The installation-wide Settings switch **Multi-agent development** defaults to off.
With it enabled, an operator session can post `{"to":"<chat ID>","role":"task-manager"}`
with `POST /api/roles/assign`. Assignment binds the full captured session reference to the chat and project. An operator can assign the role again to bind an older assignment that predates session references. A null role removes the assignment. The addressed notice
refers the recipient to the MCP tool `team_status`, whose `me` holds the caller's place, role and rights.
Built-in role cards are public product text. This local trust model assumes
processes on the machine respect MCP identity stamping. For an unassigned chat `me` has no role.

The tool list reflects the setting when the MCP session opens. Each call checks the current setting, including calls from an already open session. Claude Code and Codex read the current role again when the chat resumes or its context is compacted. This works even when the MCP session opened with the switch off. The hook checks the project, chat and captured session before returning the role text. Role re-delivery for the Cursor and OpenCode adapters is outside this stage.

### AgentOps team snapshot

When team mode is on, ops_read includes active_member and replacement for each
visible agent session. A paused team still counts. Replacement records the
successor_id, optional successor_name and time (at) of a committed transfer.
MCP returns only the caller and masks successors outside the project.
A new participation or workspace assignment clears the previous replacement.


Agents reach teams through four MCP tools and `message`. Each tool posts to its own route
with the stamped agent ID and session; the routes named ops_ below are the page's.

- `GET /api/agentops/team_tools?agent_id=&terminal=` answers `{tools}`: the team tools the
  translator lists for one chat. A worker and a critic get team_status. Null means all four.
- `POST /api/agentops/team_status` answers `{me, teams, slots, reviews, waits}` in brief, and
  with `full: true` everything the caller may see under full. An agent's read only.
- `POST /api/agentops/team_spawn` takes name, role, goal, model, reasoning and cli, or several
  such objects in agents. The CLI follows from the model: a tier, a family, a CLI or a full
  name. reasoning is fitted to the nearest level the CLI takes. A worker and a bug-hunter get
  a Git copy, the others the project's folder. Places are linked to the team's one
  critic. A caller with the graph grant and no team gets a team.
- `POST /api/agentops/team_replace` takes slot and optionally model, reasoning, cli, goal and
  force. It starts a fresh agent at the old one's last commit, hands over the open work and
  reviews, then ends the old seat. A failed launch changes nothing: replaced is false.
  Uncommitted changes or a running turn answer 409 without force.
- `POST /api/agentops/team_control` takes op and its flat fields: stop, pool_add, join, route,
  check_bot, manager, compact, policy, role, team, resource or help. The MCP resource
  `sp://team-control` holds the fields of each. The page may send it too, with team_id.
  `POST /api/agentops/ops_control` is the same route under the page's naming.

policy sets context_green and context_red, in tokens, for a place, a team or, from the
operator without team_id, the project. Each Team and ProjectSettings record in ops_read has
`context_policy: {green, red}`, the bounds in force there (400,000 and 700,000 by default). With
overview, each participant has `context: {tokens, green, red, zone, cache_cold, last_turn_at}`
after its last recorded turn, or null without one. The bounds are for a window of a
million tokens and shrink with a smaller window the status line reported. The coordinator gets one
soft message when a place enters yellow or red, and again after a compaction or a replacement.

check_bot keeps argv, a list run without a shell in a temporary folder that holds exactly the submitted commit, and timeout_s (600 by
default, 3,600 at most). Exit code 0 passes. A command that does not start or runs out of time goes to the coordinator.

Two live teams of a project cannot share a name, without regard to case: 409.

The operator page calls `POST /api/agentops/ops_read` with `project` and optional
`team_id`. It returns the project, `team_mode`, `registry`, version, event cursor,
objects, agents, sessions and available or blocked actions. When team mode is
off, no team or role is returned. The page requires the operator cookie.

Only the operator can include `terminal_id` in ops_read to observe that one linked
terminal's absolute `cwd`. The longest matching registered directory gives
`working_project` only for a unique project where the chat still has membership.
The agent's `home` is independent. On a session, `last_write_source` of `capture`
identifies `last_write_project` and `last_write_at` as the last recorded chat
turn. This timestamp says nothing about task updates. Unknown facts are null.

With `overview` true, each visible Participation also has `overview`. Without
it the answer is unchanged. The operator sees every seat. An agent sees its own
seats, and every seat of an active or paused team where it holds a coordinating
seat, with that team's assignments, work, declared revisions and checks.
Each fact has `value`, `source` (agent, cli, timer or server) and `at`.
A null value means the fact is unknown, not that all is well.

- `last_event`: the latest command on this seat's work, or a recorded chat turn.
- `quiet_s`: seconds since that event, present from 30 minutes. It does not say
  that the agent is stuck.
- `waiting` and `reviews`: whom the seat waits for, since when and why, and its
  open review attempts. The reason is null for a waiting review.
- `place`: the workspace directory and repository, with the branch recorded when
  it was created. Without `directory` no place is known.
- `head`: the commit on disk now, and `ref`, its branch, or null when detached.
  The commit is not compared with the declared revision.
- `delivery`: how many messages are undelivered, with `oldest_at` and the
  `reason` code of the oldest. A coordinator counts only messages from its own
  team (`scope` team). Message texts are never included.
- `terminal`: why the CLI stands still, or `no_known_stall`. It repeats the
  latest inspection from the last two minutes and never starts one. For a
  prompt, `text` holds up to 1000 characters as shown on the screen, or null
  when the server cannot read them. `decides` says that only the operator can
  answer it in the terminal.
- `error`: the last launch or brief delivery error, when there is one.

For a termination confirmation, the operator can send `finish_terminal_id`
instead of `terminal_id`. The linked session returns `affected_teams` with
team_id, name and project for each active participation in an accessible
project. Paused teams are included and archived teams are omitted. An empty
list means no affected teams. Null means the list was unavailable or not
requested. This read does not stop the session.

The operator can send a project and a unique request_id with these commands.
A retry uses the same body. A changed body needs a new request_id.

- `POST /api/agentops/ops_graph` creates a named team or changes a team by
  team_id and expected_version. The ordered changes array accepts hub, join,
  rename and manager operations. A join refers to an existing chat by to.
  Each participant gets a place (a hub) of its own. Name an existing place in
  slot to share it. A place's name is unique in its team, without regard to
  case, and is not like an ID: a taken name answers 409. Without a name the
  server gives the first free one after the role, such as worker-1.
  Wherever a command takes a place, its name serves as well as its ID.
  A connect change takes from_slot and to. When a name fits several teams, add team_id.
  add_project and remove_project change the projects a team works in. Any
  change to a shared team, its pause, archive and a replacement need the
  graph grant in each of those projects. Adding a project gives nobody membership or grants in it.
  A project with open assignments or requests cannot be removed.
  A subscribe change names its events: completed, escalated or checks_passed,
  when every required review passed on one revision. Its delivery is soft
  unless normal is named. An unknown event or hard delivery is refused.
  Another review of the same revision that passes sends checks_passed again.
- `POST /api/agentops/ops_access` assigns a role to a chat by to and role_id,
  previews or issues an explicit grant, or revokes by revoke_id. An override
  replaces the role's field; added_duties is appended to its duties. Changes
  to existing assignments and grants require expected_version.
- `POST /api/agentops/ops_config` changes the project's Registry settings.
  Only the operator can change settings. Registry can work independently.

For identified agents the translator supplies the calling agent and full
session. The server checks current membership and effective grants. Agent
reads include the caller's visible teams and assignments.

For graph, access and Registry settings, pass `preview: true` to validate
the same change on a read-only snapshot. The changes list gives the
affected record type, temporary ID, resulting version, reason and fields
under after. The MCP tools have no preview.
Submit the original body without preview to commit. The
server rechecks permissions and versions. A version conflict includes
version and changed, an ordered list of change reasons.

Beside each English reason, a refusal, a blocked action, a saved reason, a
launch preview and a workspace check may carry reason_code and reason_args, the values put into its text. A
blocked action may also carry next_step_code and next_step_args. The codes are listed in
backend/backend/agentops/reasons.py. code keeps its general meaning.

Team mode adds three project commands for the page. Agents use `message` with a kind. Send a request_id
for each command. Use preview to check changes without reserving a place.

- `POST /api/agentops/ops_work` creates a job for the place named in to and a
  goal. required_slots names the places whose review must pass. The page may
  send participation_id and required_hubs instead. The assigned agent can accept, start, wait or complete it using
  assignment and expected_version. A waiting start needs go. Revise the
  work with its own version. A coordinator can decide an escalated request.
  The participant gets one ordinary message when someone else creates the
  job, allows it to start, revises the work or cancels the job. Messages
  wait while team mode is off or the team is paused. A cancel is sent even
  while the team is paused.
- `POST /api/agentops/ops_request` submits a work revision to the place
  named in to, with a connection_id or an approved one-time type_id. The
  sender's place follows from its assignment of this work. Without to, a
  review goes to the team's one critic. With several critics the answer is
  422 and names them. The page may send from_hub and to_hub. The
  expected_version is the work version on submission and the request
  version on cancel, replace or handover.
- `POST /api/agentops/ops_result` identifies the exact request, attempt,
  round and revision. The executor can accept, start, wait or record an
  outcome with evidence. A late result stays in the attempt history.
  The answer goes to the participant who holds the assignment the review was
  asked for, whoever sent the request. After a replacement it goes to the
  successor. If nobody in the sending hub holds it, the managing hub is told,
  or a participant of the sending hub when there is none, and the message says so.
- `POST /api/agentops/ops_team` uses team_id, expected_version and action
  (pause, resume or archive). A graph grant must cover the whole team.
  A paused team issues no work, but its hubs, connections, subscriptions
  and request intake can be changed. Its queued requests say Team is paused.
  Preview includes the issuer, grant ID, pending requests and assignments.
  A resume also lists under missing the participants without a live session.
  Turning team mode off or on through POST /api/settings leaves each team in
  its state. What an active team could not send while the mode was off leaves
  as soon as it is on. For the operator, ops_read then has
  mode_enabled: `{at, teams: [{team_id, waited, waiting}]}`, the last time the
  mode was turned on, what waited then and what waits now, or null.
- `POST /api/agentops/ops_intent` takes work, purpose, role, round and
  optional model and count. Link a known launch by work, intent_id and
  external_id. A declaration alone does not confirm a launch.

`POST /api/agentops/ops_spawn` launches a batch for one team. Supply
project, team_id, request_id and items. Each item has a distinct key.
Use defaults for shared values. Each item can override name, role_id,
pool, cli, mode, start and workspace. Read the outcome of each item.
Each item gets a place of its own under its name. A name taken in the team
or used twice in the batch answers 409. To join an existing place, name it
in pool. The page may send hub_id instead.
Two options are off unless you set them. goal creates the first work and
its assignment together with the place; use work for existing work, never
both. grants lists permissions for the new participant in the shape of
ops_access grant, without participation_id, under the same rules. They
are checked before anything starts and given together with the place.
To retry one eligible failure, send its ID in retry, expected_version,
one matching item and a fresh request_id. If failed_step is workspace,
worktree or directory, you can change workspace.path for a new folder or worktree. Keep every other
parameter unchanged. Replaying an existing request_id returns the same launch.

Outside the project folder, Spawn passes only the Slightly Parallel server to Claude Code. Other servers in the project's MCP file stay in the project.

For OpenCode outside the project, Spawn sets `OPENCODE_CONFIG` in the new terminal to load the Slightly Parallel server and capture plugin. If the server already has this variable set, Spawn refuses the external launch.
A shell profile can override this value before OpenCode starts.
The shell keeps the value after OpenCode exits, so a manual restart in the same terminal uses the same configuration.

With Registry enabled, set workspace.type to existing and access to reader
or writer. Supply resource_id and resource_version for a registered folder,
or root, relative path and purpose to select a folder under a creation or
scan root. Use "." for the root itself. Select the project directory through
type project. Omit branch and base. Keep the selection unchanged on retry.
A new registration belongs to the initiator. Reuse preserves the owner.
Preview and launch show owner_id when visible and remaining_users for
other users. One writer may work alongside readers. A second writer gets
occupied. Reader access is a work instruction. SP does not restrict shell writes.

When actions for the team include preview_spawn, set preview to true
for a new batch to check permissions and see each item's parameters,
model_source and preflight errors. This does not reserve or start a chat.
Preview is unavailable on retry.
SP guards against parent directory renames and substitution before and
during git worktree add. For both worktrees and new directories, protection
during creation and launch excludes deliberate directory substitution
by another process running as the same user.

`POST /api/agentops/ops_replace` takes slot, the name of the place, the
participation's expected_version and to, the ID of the new chat. The page
may send participation_id instead of slot. Use preview before transferring. A workspace transfers by default
and needs workspace_version, transfer authority and a verified writer stop.
Registry and the transfer grant are required in the workspace's own project,
also when the team works in several.
If the stop cannot be verified, keep the current assignment or explicitly
set transfer to false and prepare a separate copy. Unsaved changes may
remain in the old copy. The successor needs a workspace before go.
Replacement notifies both participants without stopping their sessions.
A preview's session_stopped is true when Slightly Parallel confirmed that the
previous session ended, false when its program runs in one of the terminals,
and null when neither is known. Closing its terminal in Slightly Parallel
counts as the end when the exit was confirmed, until the chat takes another
turn or is continued in any terminal. An agent that left its CLI while its
terminal stays open is not confirmed. For the operator stop_agent then names
the participation and version for `POST /api/agentops/ops_stop`, which closes
that participant's terminal and answers stopped true or false. It closes only
an idle shell, a terminal where nothing runs, or the process the agent's hooks
ran in when the shell has no other job. Anything else, and what cannot be read, is refused with
another_program_terminal. Outside tmux stop_agent is null. A program the agent
detached from its terminal is not checked. false and null come with stop_reason and
stop_reason_code. next_step comes with next_step_code. The answer changes no rule of the transfer. resource_notice
comes with resource_notice_code.
Only the operator or a member of the managing hub with independent graph
authority can replace a coordinator. For ops_team and ops_replace,
send the preview cursor as expected_cursor to reject intervening edits.
A cursor conflict identifies cursor in fields, while launch items use
expected settings and report which settings changed.
The shared project directory stays available to both participants.
Omit transfer or set it to false for that directory. SP cannot prevent
the former participant from continuing to write there.
A replacement can receive a new role_id, a scoped grant
and a brief. The new assignment requires fresh acceptance and go.

With Registry enabled, the current writer can confirm a voluntary stop
using `POST /api/agentops/ops_resource` with action stop_writer,
slot, expected_version of the workspace and request_id.
A preview over HTTP checks the same command without releasing the writer. A stop
leaves ownership in place and blocks go and start until reassignment.

With Registry enabled, ops_read includes project resources, active uses and
workspaces, even when team mode is off. Each resource includes owner history
and remaining_users. The count includes people hidden from this reader.
The scan field reports the latest published check. Reading never starts one.
With configured scan roots, the operator or a current project coordinator
can send ops_resource with action scan and a request_id, even at interval
zero. Preview does not inspect files. A successful check returns observation_id.
Only these readers see scan.candidates, limited to continuously approved roots.
A candidate does not assign ownership or register a resource.

Action create_branch makes a local branch and registers it without checking it
out or changing any working copy. Send branch (a short name), purpose and
expires_at (a timestamp with offset, or null for permanent). repository is an
absolute path and defaults to the project's own repository. Another repository
must be inside create_roots. base defaults to the project's base. The caller
needs create_resource and becomes the owner. A branch made by the operator has
the owner operator. An existing branch is refused as occupied and is never
taken over. Repeating the request_id returns the recorded outcome and does not
run Git again: resource_id, or status pending while Git is running. After an
unclear outcome, such as a server stop, that request_id keeps answering
reconciliation_required and registers nothing. Send the command again with a
new request_id: it cancels the unclear attempt, then creates the branch, or
answers occupied when the name exists on disk. Such a branch stays unregistered.
Choose another name, or delete the branch in Git to free this one.
Preview changes nothing on disk and cancels nothing.

The same route accepts register with kind environment, address, purpose,
expires_at (timestamp with offset or null for permanent) and optional work_ids.
It records the existing environment and the owner's use. A member can register
for themselves. Acting for another owner requires create_resource or operator
access. A 409 occupied response can include owner_id for a currently visible
owner. Stored launch items omit this ID because access can change.

register also accepts an existing branch, directory or worktree, without
launching an agent. Give the address as a scan reports it: a full ref with its
repository for a branch, an absolute path for the others. repository is
optional for a worktree. The path must be inside create_roots or scan_roots.
The project's own folder is refused and never listed as a candidate: it belongs
to nobody. Branches in its repository are fine.
SP reads the disk again before it saves and changes nothing there. The operator
and current project coordinators can do this, and so can a member with
create_resource who knows the exact address. An address already in use answers
occupied. A registered address leaves scan.candidates at once. Registering a
released resource again makes a new one and keeps the old history.

Use actions use and stop_use with resource_id, expected_version and optional
workspace_id to change your own use. The operator identifies the member with
to on each of these environment actions. Each command requires request_id.

Use resource_id and expected_version to extend a deadline (expires_at or
null), transfer responsibility (to), or release a resource (reason). Transfer
does not give permission to write. With other users still active, release
ends only the caller's use. The response includes status and remaining_users.
Preview first and supply the returned cursor as expected_cursor to detect
intervening changes. No action removes the physical resource.

ops_config also takes branch_template and path_template, for example
batch/{team}/{task}. The values are {agent}, {team} and {task}. In a folder
template only the last folder may hold a value. A launch's
preview suggests the name. A name typed by hand may differ from the template
and gets a notice, never a refusal. An empty template suggests nothing.
ops_spawn takes the suggested name for a branch or path left empty. The row's
names holds the suggestion or the notice, and expected.names binds the launch
to the names shown: if they changed, the launch is refused.

The operator sets project tiers and model_defaults in ops_config settings.
Each tier maps a name to cli, model and optional reasoning. A team graph
editor can set model_defaults with ops_graph. A defaults object accepts
cli, model or tier, and reasoning. Sending an empty object clears the
selection. The server stores these preferences separately from grants.

For ops_access with an explicit role_id, send expected_role_version
to check the template as well as expected_version for the binding.
Operator ops_read marks each Workspace with workspace_type (project, worktree, directory or existing).
Older records use matching visible launch parameters or null when uncertain.

The operator's ops_read returns the pinned role_name, effective fields
and their sources on each AgentRole.

- `POST /api/agentops/capture_tag` — local capture-hook endpoint settling
  operator `#team`, `#team {name}`, `#team-role` and `#team-permissions`
  commands and immediate numbered replies on the server; requires the
  chat's `X-SP-Stop-Proof` header and matching `capture_root`.
