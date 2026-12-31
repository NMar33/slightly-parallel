"""The tables of the index over the Ultra-log, and how a record becomes rows.

``ultraindex.py`` runs what is here: ``DDL`` once, ``STEPS`` for every segment.
No query here knows a time zone or a path: moments are epoch microseconds, and
whoever groups by local time passes the offset when it asks.

A column has the name of the record's field, changed only by these rules:

- a reference to a work ends in ``_id``: ``parent_work`` → ``parent_work_id``,
  the first 64 bits of the hex id;
- a boolean starts with ``is_``: ``partial`` → ``is_partial``;
- a moment is in microseconds: ``ts`` → ``ended_at_us`` of a work, ``at_us`` of
  anything else;
- a quantity has one unit: ``_s`` and ``_mb`` become ``_ms`` and ``_bytes``;
- an element of a list becomes a row of its own table;
- a field that today's records spell differently goes to the column of the new
  name: ``trace`` → ``work_id``.

A record leaves out what it did not measure, and the column is NULL then: never
zero. Only the parts of a row's identity have a value to fall back on: ``slice``
0 and ``is_partial`` false.
"""

from __future__ import annotations

import re

from . import chatstore
from .entities import KNOWN_FILES, LOCK_KINDS
from .hookshared import DATA_BACKUP_FOLDER, GIT_BACKUP_FOLDER
from .watcher import DebouncedHandler

#: Raised when a table or a step changes: an index of another version is built anew.
VERSION = 6

DDL = """
-- One record of a unit of work. An ordinary work has one row. A long one has a slice a minute with is_partial, then a closing
-- row: the numbers of a slice are the difference from the slice before, so sums add the rows and counts take the work once
-- (works_sql()). Unique: (work_id, slice), and at most one row of a work with NOT is_partial.
-- NULL means «not measured», never zero. The resource columns are NULL on every record written before the new recorder.
CREATE TABLE work_events (
  work_id               UBIGINT  NOT NULL,  -- of `work`, or of a request's `trace`; else a hash of (pid, time, name)
  slice                 INTEGER  NOT NULL,
  is_partial            BOOLEAN  NOT NULL,
  parent_work_id        UBIGINT,            -- the work this one ran inside, and which waited for it
  cause_work_id         UBIGINT,            -- the work that started it without waiting
  root_work_id          UBIGINT,            -- the top of the chain of parents
  -- `kind`: request | loop | work | delivery | backoff | hook | process_table; log and rebuild_stages: rows made of those
  record_kind           VARCHAR  NOT NULL,
  work_kind             VARCHAR,            -- request | loop | pool | task | rebuild | start | stage: a named part of the work it is in
  owner                 VARCHAR,            -- module:function; NULL in old records
  owner_key             VARCHAR  NOT NULL,  -- the name old and new records share: 'GET /api/x', 'loop:pings', else the owner
  thread_kind           VARCHAR,            -- loop | pool | own | process: a phase of the start, counted for all threads
  result                VARCHAR,            -- ok | error | cancelled
  is_after_parent       BOOLEAN,
  children_open_count   INTEGER,
  folded_tasks_count    INTEGER,
  server_pid            INTEGER  NOT NULL,
  server_started_us     BIGINT,             -- NULL in old records: versions_sql() finds the start by time
  ended_at_us           BIGINT   NOT NULL,  -- epoch; the start is ended_at_us - ms * 1000
  mono_ns               BIGINT,
  record_schema         INTEGER,
  ms                    DOUBLE,             -- NULL: the log has only the moment
  cpu_ms                DOUBLE,             -- of the work itself, without its children
  cpu_scope             VARCHAR,            -- work; last_pool_job: the old field worker.thread_cpu_ms
  cpu_tree_ms           DOUBLE,             -- with the child works it waited for
  steps_count           INTEGER,            -- steps on the event loop
  runq_ms               DOUBLE,
  pool_queue_ms         DOUBLE,             -- of a pool job; of a request only in old records: now its jobs have it
  lock_wait_ms          DOUBLE,             -- edges of kind lock
  file_wait_ms          DOUBLE,             -- edges of kind file: a lock on a file
  notify_wait_ms        DOUBLE,             -- inside the wait() of a condition
  child_wait_ms         DOUBLE,
  child_count           INTEGER,
  waits_cut_count       INTEGER,
  vol_switches_count    BIGINT,
  invol_switches_count  BIGINT,
  minor_faults_count    BIGINT,
  major_faults_count    BIGINT,
  read_logical_bytes    BIGINT,
  write_logical_bytes   BIGINT,
  read_calls_count      BIGINT,
  write_calls_count     BIGINT,
  read_physical_bytes   BIGINT,
  write_physical_bytes  BIGINT,
  write_cancelled_bytes BIGINT,
  method                VARCHAR,
  route                 VARCHAR,
  operation             VARCHAR,
  status                SMALLINT,
  is_complete           BOOLEAN,
  is_failed             BOOLEAN,
  headers_ms            DOUBLE,
  dispatch_ms           DOUBLE,
  body_bytes            BIGINT,
  sql_rows              INTEGER,
  response_rows         INTEGER,
  known_agents          INTEGER,
  active_agents_60s     INTEGER,
  tool                  VARCHAR,            -- hooks
  event                 VARCHAR,            -- backoff
  reason                VARCHAR,            -- delivery, backoff, rebuild
  attempt               INTEGER,
  fails                 INTEGER,
  is_delivered          BOOLEAN,
  -- a rebuild of the views; its `reason` says why it read every file or not
  chats_count           INTEGER,            -- chats it was told of
  sources               MAP(VARCHAR, INTEGER), -- the files that moved, by name: only the server's own names, else 'other'
  tables_count          INTEGER,            -- tables it published
  chat_tables_reason    VARCHAR,            -- why all tables made from the chats were made again; NULL: they were not
  chat_tables_written   VARCHAR,            -- changed_chats: the other chats' rows were copied; all_chats
  segment_id            INTEGER  NOT NULL); -- index_segments: the rows of one segment come and go together

-- Named parts of a work that have no record of their own: view_hold, the steps of a delivery, and in old records pid_walk
-- and agent_links, which are works of the kind `stage` now. Parts may overlap.
CREATE TABLE work_stages (
  work_id               UBIGINT  NOT NULL,
  stage                 VARCHAR  NOT NULL,
  ms                    DOUBLE   NOT NULL,
  segment_id            INTEGER  NOT NULL);

-- One element of `waits`: this work waited wait_ms because of that holder.
CREATE TABLE wait_edges (
  work_id               UBIGINT  NOT NULL,  -- who waited
  slice                 INTEGER  NOT NULL,
  wait_kind             VARCHAR  NOT NULL,  -- lock | notify | file | child
  resource              VARCHAR,            -- NULL in old records of file locks
  holder_work_id        UBIGINT,            -- NULL: unknown
  holder_owner          VARCHAR,
  holder_pid            INTEGER,            -- a holder in another process
  wait_ms               DOUBLE   NOT NULL,
  wait_started_us       BIGINT,             -- the start of the work + `started_ms` of the edge; NULL in old records
  ended_at_us           BIGINT   NOT NULL,  -- the end of the waiting work
  segment_id            INTEGER  NOT NULL);

-- What one segment says of a child program: both its records joined, or the one that is there. A segment holds only its own
-- half of a child that ran on into the next one; the view child_runs has every child once (child_runs_sql()). Ask that one.
CREATE TABLE child_records (
  work_id               UBIGINT,            -- the work that started it; NULL: outside a work
  server_pid            INTEGER  NOT NULL,
  is_from_hook          BOOLEAN  NOT NULL,
  executable            VARCHAR  NOT NULL,
  operation             VARCHAR,            -- git subcommand, tmux command
  target_key            UBIGINT,            -- hash of the repository label, to tell equal calls apart; no name
  ended_at_us           BIGINT   NOT NULL,  -- without an exit line: the moment of the spawn
  spawn_ms              DOUBLE,             -- the call that started it; NULL: no spawn line
  ms                    DOUBLE,             -- NULL: no exit line
  exit_code             INTEGER,
  cpu_user_ms           DOUBLE,
  cpu_system_ms         DOUBLE,
  minor_faults_count    BIGINT,
  major_faults_count    BIGINT,
  vol_switches_count    BIGINT,
  invol_switches_count  BIGINT,
  read_logical_bytes    BIGINT,
  write_logical_bytes   BIGINT,
  read_physical_bytes   BIGINT,
  write_physical_bytes  BIGINT,
  write_cancelled_bytes BIGINT,
  is_io_missed          BOOLEAN,
  spawned_ts            DOUBLE,             -- as the records say it, seconds: the two are joined by equality. NULL: old records
  segment_id            INTEGER  NOT NULL);

-- One file watcher event. Neither the path nor the debug text is kept.
CREATE TABLE fs_events (
  at_us                 BIGINT   NOT NULL,
  area                  VARCHAR  NOT NULL,  -- catalogue | chats | ledgers | git-backup | monitor | terminal | hidden | other
  name                  VARCHAR  NOT NULL,  -- masked file name
  mask                  VARCHAR  NOT NULL,  -- inotify mask as written
  is_record_change      BOOLEAN  NOT NULL,  -- the server's own filter would call it a change
  catalogue_version     INTEGER,
  segment_id            INTEGER  NOT NULL);

-- `cpu`: one window of the stack sampler, its stacks, and their texts stored once. weight_ms is an estimate.
CREATE TABLE cpu_windows (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  span_ms               DOUBLE,
  samples_count         INTEGER,
  mode                  VARCHAR,
  switch_interval_ms    DOUBLE,
  lag_p50_ms            DOUBLE,
  lag_p95_ms            DOUBLE,
  lag_max_ms            DOUBLE,
  segment_id            INTEGER  NOT NULL);
CREATE TABLE cpu_stacks (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  work_id               UBIGINT,            -- NULL: the sample was outside a work
  owner                 VARCHAR,
  thread_kind           VARCHAR,
  stack_id              UBIGINT  NOT NULL,
  weight_ms             DOUBLE,
  segment_id            INTEGER  NOT NULL);
CREATE TABLE stack_texts (stack_id UBIGINT PRIMARY KEY, frames VARCHAR[] NOT NULL);
-- `threads` of snapshot and cpu records.
CREATE TABLE thread_cpu (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  record_kind           VARCHAR  NOT NULL,
  name                  VARCHAR,
  thread_kind           VARCHAR,
  cpu_ms                DOUBLE,
  in_work_cpu_ms        DOUBLE,
  segment_id            INTEGER  NOT NULL);

-- The process and the machine at a moment: `snapshot` once a minute, `resources` every 5 s. Each fills its own columns.
CREATE TABLE server_snapshots (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  record_kind           VARCHAR  NOT NULL,  -- snapshot | resources
  source                VARCHAR,            -- of resources: monitor | server_minute; NULL: its line with counters
  span_ms               DOUBLE,
  code_version          VARCHAR,
  cpu_pct               DOUBLE,             -- of the whole machine
  memory_pct            DOUBLE,
  process_cpu_pct       DOUBLE,             -- of the whole machine: times the cores gives percent of one core
  rss_bytes             BIGINT,
  peak_bytes            BIGINT,
  vm_bytes              BIGINT,
  swap_bytes            BIGINT,
  cpu_user_ms           DOUBLE,             -- since the start of the process
  cpu_system_ms         DOUBLE,
  allocated_blocks_count BIGINT,
  gc_collections_count  BIGINT[],
  gc_collected_count    BIGINT[],
  threads_count         INTEGER,
  fds_count             INTEGER,
  child_processes       INTEGER,
  asyncio_tasks         INTEGER,
  python_threads        MAP(VARCHAR, INTEGER),
  loop_cpu_ms           DOUBLE,
  loop_named_cpu_ms     DOUBLE,
  loop_steps_count      BIGINT,
  observer_cpu_ms       DOUBLE,
  dropped_records_count BIGINT,
  projects_count        INTEGER,
  chats_count           INTEGER,
  chat_bytes_total      BIGINT,
  chat_bytes_max        BIGINT,
  tabs_count            INTEGER,
  data_changes_count    BIGINT,
  psi_cpu_some_pct      DOUBLE,
  psi_io_some_pct       DOUBLE,
  psi_memory_some_pct   DOUBLE,
  segment_id            INTEGER  NOT NULL);

-- `census`: how many objects of each type the server held when its memory grew (census.py), and its `types`.
CREATE TABLE censuses (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  rule                  VARCHAR,            -- slope | ceiling
  rss_bytes             BIGINT,
  slope_mb_per_h        DOUBLE,             -- NULL: under the ceiling's rule there may be too few minutes for a slope
  slope_r2              DOUBLE,
  slope_minutes_count   INTEGER,
  listing_ms            DOUBLE,             -- all other threads of the server stood still so long
  ms                    DOUBLE,
  objects_count         BIGINT,             -- only what the garbage collector follows: no str, bytes or numbers
  types_cut_count       INTEGER,            -- types that have no row in census_types
  segment_id            INTEGER  NOT NULL);
CREATE TABLE census_types (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  type                  VARCHAR  NOT NULL,  -- module:class
  objects_count         BIGINT   NOT NULL,
  segment_id            INTEGER  NOT NULL);

-- A start of the server: its `start` record, and the line «Application startup complete». starts_sql() takes one of them.
-- started_at_us of a record is the start of the process, so the phases are in the life they began; of a line, its moment.
CREATE TABLE server_starts (
  server_pid            INTEGER  NOT NULL,
  started_at_us         BIGINT   NOT NULL,
  record_kind           VARCHAR  NOT NULL,  -- start | log
  code_version          VARCHAR,            -- `version`; NULL in old records
  python                VARCHAR,
  platform              VARCHAR,
  loop                  VARCHAR,
  switch_interval_ms    DOUBLE,
  cpu_count             INTEGER,
  clock_tick_ms         DOUBLE,
  page_bytes            INTEGER,
  is_linux_counters     BOOLEAN,
  ms                    DOUBLE,             -- from the start of the process until it was ready
  phase_work_ids        UBIGINT[],          -- the works that add up to ms, in order
  supervisor_wait_ms    DOUBLE,             -- before the process: until the old server was gone; NULL: there was none
  launcher_ms           DOUBLE,             -- from then, or from `sp.py up`, to the start of the process
  segment_id            INTEGER  NOT NULL,
  PRIMARY KEY (server_pid, started_at_us, record_kind));

-- Lines of the server's own log that mark a moment.
CREATE TABLE log_marks (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  level                 VARCHAR  NOT NULL,
  logger                VARCHAR  NOT NULL,
  mark                  VARCHAR,            -- the known kind of line; NULL: no name for it, its text stays in the segment
  segment_id            INTEGER  NOT NULL);

-- `works` of an open_works record: works still going at a moment.
CREATE TABLE open_works (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  work_id               UBIGINT  NOT NULL,
  owner                 VARCHAR,
  work_kind             VARCHAR,
  thread_kind           VARCHAR,
  age_ms                BIGINT   NOT NULL,
  cpu_ms                DOUBLE,
  waiting_kind          VARCHAR,            -- lock | notify | file | child | none
  waiting_on_work_id    UBIGINT,
  works_cut_count       INTEGER,
  segment_id            INTEGER  NOT NULL);

-- `ws`: the life of a terminal connection. Its processor is in work_events under the same work_id.
CREATE TABLE ws_events (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  work_id               UBIGINT  NOT NULL,
  phase                 VARCHAR  NOT NULL,  -- open | first_frame | close
  route                 VARCHAR,
  first_frame_ms        DOUBLE,
  ms                    DOUBLE,
  frames_out_count      BIGINT,
  frames_in_count       BIGINT,
  bytes_out             BIGINT,
  bytes_in              BIGINT,
  send_queue_max_bytes  BIGINT,
  close_code            INTEGER,
  segment_id            INTEGER  NOT NULL);

-- `rows` of a reread record: files opened again unchanged.
CREATE TABLE file_rereads (
  at_us                 BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  span_ms               DOUBLE,
  work_owner            VARCHAR,            -- NULL: opened outside a work
  file                  VARCHAR  NOT NULL,
  opens_count           BIGINT   NOT NULL,
  unchanged_opens_count BIGINT   NOT NULL,
  files_count           BIGINT,
  unchanged_bytes       BIGINT   NOT NULL,
  segment_id            INTEGER  NOT NULL);

-- `client`: one row a minute from an open page of the application (termlog.client_record), its pages and its API calls.
CREATE TABLE client_minutes (
  at_us                 BIGINT   NOT NULL,
  minute_us             BIGINT   NOT NULL,  -- `t`: the minute the counters belong to
  server_pid            INTEGER  NOT NULL,
  record_schema         INTEGER,
  surface               VARCHAR,            -- `where`: window | browser
  longtasks_count       BIGINT,
  longtask_ms           DOUBLE,
  longtask_max_ms       DOUBLE,
  js_errors_count       BIGINT,
  fetch_errors_count    BIGINT,
  xterm_errors_count    BIGINT,
  heap_bytes            BIGINT,
  heap_limit_bytes      BIGINT,
  app_bytes             BIGINT,             -- `mem.app_kb` * 1024
  self_ms               DOUBLE,
  self_events_count     BIGINT,
  segment_id            INTEGER  NOT NULL);
CREATE TABLE client_routes (
  at_us                 BIGINT   NOT NULL,
  minute_us             BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  route                 VARCHAR  NOT NULL,
  active_ms             DOUBLE,
  frames_count          BIGINT,
  frames_over_50_count  BIGINT,
  frames_over_200_count BIGINT,
  frame_max_ms          DOUBLE,
  longtasks_count       BIGINT,
  longtask_ms           DOUBLE,
  longtask_max_ms       DOUBLE,
  segment_id            INTEGER  NOT NULL);
CREATE TABLE client_api (
  at_us                 BIGINT   NOT NULL,
  minute_us             BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  route                 VARCHAR  NOT NULL,
  calls_count           BIGINT,
  ms                    DOUBLE,
  max_ms                DOUBLE,
  failed_count          BIGINT,
  segment_id            INTEGER  NOT NULL);
CREATE TABLE client_frames (
  at_us                 BIGINT   NOT NULL,
  minute_us             BIGINT   NOT NULL,
  server_pid            INTEGER  NOT NULL,
  doing                 VARCHAR  NOT NULL,  -- scroll | output | paste | typing | idle
  frames_hist           BIGINT[],
  frame_max_ms          DOUBLE,
  segment_id            INTEGER  NOT NULL);
"""

CURSOR_DDL = """
CREATE TABLE index_info (version INTEGER NOT NULL);
-- The segments that are in, each with all its rows. Known by name and size.
CREATE TABLE index_segments (
  segment_id            INTEGER  PRIMARY KEY,
  name                  VARCHAR  UNIQUE NOT NULL,   -- without .gz
  server_pid            INTEGER  NOT NULL,
  disk_bytes            BIGINT   NOT NULL,
  records               BIGINT   NOT NULL,
  skipped_lines         BIGINT   NOT NULL,          -- lines that are not a record: torn by a kill
  first_us              BIGINT,
  last_us               BIGINT,
  indexed_at_us         BIGINT   NOT NULL,
  index_ms              DOUBLE   NOT NULL);
"""

LIVES_DDL = """
-- A server life that is over: another start came after it. Written once, when the life ends.
CREATE TABLE server_lives (
  server_pid            INTEGER  NOT NULL,
  started_at_us         BIGINT   NOT NULL,
  ended_at_us           BIGINT   NOT NULL,          -- the next start
  code_version          VARCHAR,
  harm_minutes          INTEGER  NOT NULL,          -- after the first ten minutes: the terminal routes' p95 of 5 minutes above 5 s
  PRIMARY KEY (server_pid, started_at_us));
-- What a call cost in a finished life, its first ten minutes left out.
CREATE TABLE life_route_prices (
  server_pid            INTEGER  NOT NULL,
  started_at_us         BIGINT   NOT NULL,
  record_kind           VARCHAR  NOT NULL,          -- request | loop | work
  owner_key             VARCHAR  NOT NULL,
  calls                 BIGINT   NOT NULL,          -- finished works, not their slices
  p50_ms                DOUBLE   NOT NULL,
  p95_ms                DOUBLE   NOT NULL,
  p50_cpu_ms            DOUBLE,                     -- NULL: not measured, or only the last pool job was
  PRIMARY KEY (server_pid, started_at_us, record_kind, owner_key));
"""

#: What the optimizer supposed and what came of it. No record holds it, so it cannot be built again:
#: it is kept apart from the index, in the data folder, where the backups take it and the watcher passes it over
#: (ultraindex.journal).
JOURNAL_DDL = """
CREATE TEMP TABLE optimizer_journal (
  entry_id              INTEGER  PRIMARY KEY,
  written_at_us         BIGINT   NOT NULL,
  candidate             VARCHAR  NOT NULL,          -- an owner_key, a lock or a file
  mart                  VARCHAR  NOT NULL,          -- the query that named it
  hypothesis            VARCHAR  NOT NULL,
  evidence_sql          VARCHAR  NOT NULL,
  metric                VARCHAR  NOT NULL,          -- what will be compared, with its unit
  value_before          DOUBLE   NOT NULL,
  value_forecast        DOUBLE   NOT NULL,
  ceiling_pct           DOUBLE,                     -- the most the change can give (Amdahl)
  experiment            VARCHAR,                    -- what was run on a copy, and its result
  change_commit         VARCHAR,
  applied_start_us      BIGINT,                     -- server_starts.started_at_us of the first life with the change or the new price
  value_after           DOUBLE,                     -- NULL until checked
  checked_at_us         BIGINT,
  verdict               VARCHAR,                    -- open | confirmed | refuted | no effect
  -- The operator took the candidate's price from applied_start_us on for normal: that closes an open price jump.
  accepted_as_normal    BOOLEAN  NOT NULL DEFAULT false);
"""


def table_names(ddl: str) -> list[str]:
    return re.findall(r"CREATE (?:TEMP )?TABLE (\w+) \(", ddl)


def columns(ddl: str, table: str) -> list[str]:
    body = re.split(rf"TABLE {table} \(", ddl)[1].split(");")[0]
    return [m[1] for m in re.finditer(r"(?:^\s*|, )([a-z]\w*) +(?=[A-Z])", body, re.M)]


#: Every table the rows of a segment go to. ``stack_texts`` is shared by all segments.
SHARED_TABLES = ["stack_texts"]
SEGMENT_TABLES = [t for t in table_names(DDL) if t not in SHARED_TABLES]

# ---------------------------------------------------------------- one row per work

# The numbers of a work's slices add up; anything else is what its last slice says.
_ADDS = re.compile(r"(^|_)ms$|_bytes$|_count$|_rows$")
_LAST = {"children_open_count", "headers_ms", "dispatch_ms", "chats_count", "tables_count"}


def works_sql(source: str = "work_events") -> str:
    """A query with one row per work: a long work's slices added up. ``is_partial`` then
    says that its closing row has not been seen."""
    parts = []
    for c in columns(DDL, "work_events"):
        if c == "work_id":
            parts.append(c)
        elif c == "is_partial":
            parts.append("bool_and(is_partial) AS is_partial")
        elif c in ("slice", "ended_at_us", "segment_id"):
            parts.append(f"max({c}) AS {c}")
        elif _ADDS.search(c) and c not in _LAST:
            whole = c.endswith(("_bytes", "_count", "_rows"))
            parts.append(f"CAST(sum({c}) AS BIGINT) AS {c}" if whole else f"sum({c}) AS {c}")
        else:
            parts.append(f"arg_max({c}, slice) AS {c}")
    long = f"SELECT work_id FROM {source} WHERE is_partial OR slice>0"
    return (f"SELECT * FROM {source} WHERE work_id NOT IN ({long}) UNION ALL BY NAME "
            f"SELECT {', '.join(parts)} FROM {source} WHERE work_id IN ({long}) GROUP BY work_id")


def starts_sql(source: str = "server_starts") -> str:
    """One row per start of the server: its ``start`` record, or the log line where there is none."""
    return f"""SELECT * FROM {source} s WHERE NOT (record_kind='log' AND EXISTS (
      SELECT 1 FROM {source} r WHERE r.record_kind='start' AND r.server_pid=s.server_pid
        AND r.started_at_us BETWEEN s.started_at_us-{START_TAKES_AT_MOST_S * 1_000_000} AND s.started_at_us))"""


def versions_sql(works: str = "work_events", starts: str = "server_starts") -> str:
    """Works, or other rows with ``server_pid`` and ``ended_at_us``, with the start and the code version they ran under.
    On a connection of ``ultraindex.fresh`` name both sources, ``now_…``: a bare ``server_starts`` is only what is not in
    the index yet."""
    return f"""SELECT w.*, s.started_at_us AS start_us, s.code_version FROM {works} w
      ASOF LEFT JOIN ({starts_sql(starts)}) s ON s.server_pid=w.server_pid AND s.started_at_us<=w.ended_at_us"""


#: What both records of a child say of it beside its moment. Inside a segment, which is of one server life, the step
#: ``pair`` needs no more; across segments the life is told too (``start_us``), and the moments are equal, never near.
_SAME_CHILD = ("executable", "work_id")
_ONE_CHILD = ("server_pid", "start_us", *_SAME_CHILD, "spawned_ts")


def _same(names: tuple[str, ...]) -> str:
    """That ``s`` and ``e``, a start and an end, have the same values, also where both have none."""
    return " AND ".join(f"s.{c} IS NOT DISTINCT FROM e.{c}" for c in names)


def child_runs_sql(records: str = "child_records", starts: str = "server_starts") -> str:
    """One row per child program. A start and an end that different segments hold are joined here, when the question is
    asked, and not when a segment comes in: so it does not matter which came first, whether one came again, or whether
    it is in the index yet. Until the end is there, the start is the child's row."""
    half = "spawned_ts IS NOT NULL AND NOT is_from_hook AND (spawn_ms IS NULL)<>(ms IS NULL)"
    same, own = _same((*_ONE_CHILD, "nth")), "EXCLUDE (start_us, code_version, nth)"
    return f"""WITH placed AS ({versions_sql(f"(SELECT * FROM {records} WHERE {half})", starts)}),
      halves AS MATERIALIZED (SELECT *, row_number() OVER (PARTITION BY {', '.join(_ONE_CHILD)}, ms IS NULL ORDER BY ended_at_us, segment_id) AS nth FROM placed),
      s AS (SELECT * FROM halves WHERE ms IS NULL), e AS (SELECT * FROM halves WHERE ms IS NOT NULL)
    SELECT * FROM {records} WHERE NOT ({half})
    UNION ALL SELECT e.* {own} REPLACE (s.spawn_ms AS spawn_ms) FROM e LEFT JOIN s ON {same}
    UNION ALL SELECT s.* {own} FROM s ANTI JOIN e ON {same}"""


#: The name rebuilds of the views share: the records of them, and the log line that is all an old segment has.
REBUILD_KEY = "rebuild:views"
#: The stages of a rebuild that old requests carried a copy of, by the name such a stage has as a work of its own now.
REBUILD_STAGES = {"derive": "backend.db:ViewStore._derive", "materialize": "backend.db:ViewStore._materialize_sessions"}
#: The clock of a record's moment and the one of its length differ by less.
SAME_REBUILD_US = 1000


def recorded_rebuilds_sql(lines: str, records: str, where: str = "true") -> str:
    """The rows made of the line «views rebuilt» that a rebuild's own record covers: it wrote the line while it ran."""
    return f"""SELECT l.work_id FROM (SELECT * FROM {lines} WHERE record_kind='log' AND owner_key='{REBUILD_KEY}') l
      JOIN (SELECT * FROM {records} WHERE record_kind='work' AND owner_key='{REBUILD_KEY}') r ON l.server_pid=r.server_pid
        AND l.ended_at_us BETWEEN r.ended_at_us-CAST(r.ms*1000 AS BIGINT)-{SAME_REBUILD_US} AND r.ended_at_us+{SAME_REBUILD_US} WHERE {where}"""


#: From a process's ``start`` record to «Application startup complete», at the very most.
START_TAKES_AT_MOST_S = 3600

# ---------------------------------------------------------------- reading a record

def _map_struct(*fields: str) -> str:
    return f"MAP(VARCHAR, STRUCT({', '.join(fields)}))"


_ROUTE_COUNTS_TYPE = _map_struct(
    "active_ms DOUBLE", "frames BIGINT", "frames_over_50 BIGINT", "frames_over_200 BIGINT",
    "frame_max_ms DOUBLE", "longtasks BIGINT", "longtask_ms DOUBLE", "longtask_max_ms DOUBLE",
)
_API_COUNTS_TYPE = _map_struct("n BIGINT", "ms DOUBLE", '"max" DOUBLE', "failed BIGINT")

#: Every key the index knows, declared before a line is read: a key that a line does not
#: have becomes a NULL of its type, and a key that is not here is passed over.
FIELDS = {
    # common
    "ts": "DOUBLE", "kind": "VARCHAR", "schema": "INTEGER", "mono_ns": "BIGINT", "started_ts": "DOUBLE",
    "trace": "VARCHAR", "tool": "VARCHAR",
    # a unit of work
    "work": "VARCHAR", "parent_work": "VARCHAR", "cause_work": "VARCHAR", "root_work": "VARCHAR",
    "work_kind": "VARCHAR", "owner": "VARCHAR", "thread_kind": "VARCHAR",
    "result": "VARCHAR", "after_parent": "BOOLEAN", "children_open_count": "INTEGER",
    "folded_tasks_count": "INTEGER", "partial": "BOOLEAN", "slice": "INTEGER",
    "ms": "DOUBLE", "cpu_ms": "DOUBLE", "cpu_tree_ms": "DOUBLE", "steps_count": "INTEGER", "runq_ms": "DOUBLE",
    "pool_queue_ms": "DOUBLE", "lock_wait_ms": "DOUBLE", "file_wait_ms": "DOUBLE",
    "notify_wait_ms": "DOUBLE", "child_wait_ms": "DOUBLE", "child_count": "INTEGER",
    "waits_cut_count": "INTEGER",
   
    "waits": "STRUCT(wait_kind VARCHAR, resource VARCHAR, holder_work VARCHAR, "
             "holder_owner VARCHAR, holder_pid INTEGER, wait_ms DOUBLE, started_ms DOUBLE)[]",
    "vol_switches_count": "BIGINT", "invol_switches_count": "BIGINT", "minor_faults_count": "BIGINT",
    "major_faults_count": "BIGINT", "read_logical_bytes": "BIGINT",
    "write_logical_bytes": "BIGINT", "read_calls_count": "BIGINT", "write_calls_count": "BIGINT",
    "read_physical_bytes": "BIGINT", "write_physical_bytes": "BIGINT",
    "write_cancelled_bytes": "BIGINT",
    # requests, loops, deliveries, hooks of today
    "method": "VARCHAR", "route": "VARCHAR", "status": "INTEGER", "complete": "BOOLEAN", "headers_ms": "DOUBLE",
    "dispatch_ms": "DOUBLE", "body_bytes": "BIGINT",
    "sql_rows": "INTEGER", "response_rows": "INTEGER", "known_agents": "INTEGER",
    "active_agents_60s": "INTEGER", "view_wait_ms": "DOUBLE", "view_hold_ms": "DOUBLE",
    "file_lock_wait_ms": "DOUBLE", "agent_links_ms": "DOUBLE", "pid_walk": "STRUCT(ms DOUBLE)",
    "worker": "STRUCT(queued_ms DOUBLE, entered_ms DOUBLE, thread_cpu_ms DOUBLE)",
    "rebuild_stages": "STRUCT(stage VARCHAR, finished_ms DOUBLE, wall_ms DOUBLE, thread_cpu_ms DOUBLE)[]",
    "operation": "VARCHAR", "failed": "BOOLEAN",
    "delivered": "BOOLEAN", "reason": "VARCHAR", "attempt": "INTEGER", "stages": "MAP(VARCHAR, DOUBLE)",
    "event": "VARCHAR", "fails": "INTEGER", "held_s": "DOUBLE",
    "sources": "MAP(VARCHAR, INTEGER)", "tables_count": "INTEGER", "chat_tables_reason": "VARCHAR", "chat_tables_written": "VARCHAR",
    # child programs
    "spawned_ts": "DOUBLE", "executable": "VARCHAR", "phase": "VARCHAR", "git_subcommand": "VARCHAR", "git_repo": "VARCHAR",
    "exit_code": "INTEGER", "cpu_user_ms": "DOUBLE",
    "cpu_system_ms": "DOUBLE", "io_missed": "BOOLEAN",
    # open_works, ws
   
    "works": "STRUCT(work VARCHAR, owner VARCHAR, work_kind VARCHAR, thread_kind VARCHAR, "
             "age_ms DOUBLE, cpu_ms DOUBLE, waiting_kind VARCHAR, waiting_on_work VARCHAR)[]",
    "works_cut_count": "INTEGER", "first_frame_ms": "DOUBLE", "frames_out_count": "BIGINT",
    "frames_in_count": "BIGINT", "bytes_out": "BIGINT", "bytes_in": "BIGINT",
    "send_queue_max_bytes": "BIGINT", "close_code": "INTEGER",
    # snapshot and resources; `threads` is a number in resources and a list in snapshot and cpu
    "span_s": "DOUBLE", "version": "VARCHAR", "rss_bytes": "DOUBLE", "vm_bytes": "BIGINT",
    "swap_bytes": "BIGINT", "allocated_blocks_count": "BIGINT",
    "gc_collections_count": "BIGINT[]", "gc_collected_count": "BIGINT[]", "threads_count": "INTEGER",
    "fds_count": "INTEGER", "loop_cpu_ms": "DOUBLE",
    "loop_named_cpu_ms": "DOUBLE", "loop_steps_count": "BIGINT", "observer_cpu_ms": "DOUBLE", "threads": "JSON",
    "dropped_records_count": "BIGINT",
    "projects_count": "INTEGER", "chats_count": "INTEGER", "chat_bytes_total": "BIGINT",
    "chat_bytes_max": "BIGINT", "tabs_count": "INTEGER", "data_changes_count": "BIGINT",
    "psi_cpu_some_pct": "DOUBLE", "psi_io_some_pct": "DOUBLE", "psi_memory_some_pct": "DOUBLE",
    "source": "VARCHAR", "cpu_pct": "DOUBLE", "system_cpu_pct": "DOUBLE",
    "memory_pct": "DOUBLE", "process_cpu_pct": "DOUBLE", "rss_mb": "DOUBLE", "peak_mb": "DOUBLE",
    "open_files": "INTEGER", "child_processes": "INTEGER",
    "asyncio_tasks": "INTEGER", "python_threads": "MAP(VARCHAR, INTEGER)", "cpu_user_s": "DOUBLE",
    "cpu_system_s": "DOUBLE",
    # census
    "rule": "VARCHAR", "slope_mb_per_h": "DOUBLE", "slope_r2": "DOUBLE", "slope_minutes_count": "INTEGER", "listing_ms": "DOUBLE",
    "objects_count": "BIGINT", "types": "STRUCT(type VARCHAR, objects_count BIGINT)[]", "types_cut_count": "INTEGER",
    # cpu, reread, start, client
    "samples_count": "INTEGER", "mode": "VARCHAR", "switch_interval_ms": "DOUBLE",
    "lag_ms": "STRUCT(p50 DOUBLE, p95 DOUBLE, max DOUBLE)",
    "stacks": "STRUCT(work VARCHAR, owner VARCHAR, thread_kind VARCHAR, frames VARCHAR[], weight_ms DOUBLE)[]",
    "frames": "JSON",
    "t": "BIGINT", "where": "VARCHAR",
    "routes": _ROUTE_COUNTS_TYPE,
    "api": _API_COUNTS_TYPE,
    "longtasks": 'STRUCT(n BIGINT, "max" DOUBLE, ms DOUBLE)',
    "errors": 'STRUCT(js BIGINT, "fetch" BIGINT, xterm BIGINT)',
    "mem": "STRUCT(heap BIGINT, heap_limit BIGINT, app_kb BIGINT)",
    "self": "STRUCT(ms DOUBLE, events BIGINT)",

    "rows": "STRUCT(work_owner VARCHAR, file VARCHAR, opens_count BIGINT, "
            "unchanged_opens_count BIGINT, files_count BIGINT, unchanged_bytes BIGINT)[]",
    "python": "VARCHAR", "platform": "VARCHAR", "loop": "VARCHAR", "cpu_count": "INTEGER",
    "clock_tick_ms": "DOUBLE", "page_bytes": "INTEGER", "linux_counters": "BOOLEAN",
    "phases": "VARCHAR[]", "supervisor_wait_ms": "DOUBLE", "launcher_ms": "DOUBLE",
    # the server's own log
    "level": "VARCHAR", "logger": "VARCHAR", "message": "VARCHAR",
}

# ---------------------------------------------------------------- the names in a log line

#: Lines of the server's log that mark a moment, by a part of their text.
MARKS = [
    ("Application startup complete", "app_started"), ("git logs warm", "start_git_warm"),
    ("task statistics warm", "start_stats_warm"), ("turn times:", "start_turn_times"),
    ("start backfills finished", "start_backfills"), ("connection open", "ws_open"),
    ("tmux did not answer", "tmux_timeout"), ("views rebuilt", "views_rebuilt"),
    ("Shutting down", "shutdown"), ("terminal restore failed", "restore_failed"),
]
# The start jobs that say when they are done: the only trace old records have of them.
_START_JOBS = {mark: "startup:" + mark.removeprefix("start_") for _, mark in MARKS if mark.startswith("start_")}

_NAME_KINDS = [
    *LOCK_KINDS,
    (r"^\.?claude-code-.*\.tmp$", ".claude-code-*.tmp"), (r"^claude-code-.*\.json$", "claude-code-*.json"),
    (r"^tmp_(pack|obj|idx)_", "tmp_pack_*"), (r"^pack-", "pack-*"),
]
_SUFFIXES = r"(\.(?:lock|tmp|jsonl|json|csv|md|py|pyc|sqlite|ts|tsx|js|png|svg|log|gz|txt|html|pid|parquet))$"
# For Python, whose ``$`` is also found before a line break at the end.
_NAME_FORMS = [(re.compile(rx.replace("$", r"\Z")), label) for rx, label in _NAME_KINDS]
_SUFFIX_FORM = re.compile(_SUFFIXES.replace("$", r"\Z"))
_CHANGES = r"IN_(?:MODIFY|CREATE|DELETE|MOVED_TO)(?:\||$)"
_IGNORED = DebouncedHandler.IGNORED_DIRS | {GIT_BACKUP_FOLDER, DATA_BACKUP_FOLDER}

# ---------------------------------------------------------------- pieces of SQL


def quoted(items) -> str:
    return "(" + ", ".join("'" + str(i).replace("'", "''") + "'" for i in sorted(items)) + ")"


def _ref(x: str) -> str:
    """A work's id as 64 bits: its first 16 hex digits, or a hash where the id is not hex."""
    return f"CASE WHEN {x} IS NOT NULL THEN coalesce(TRY_CAST('0x' || left({x}, 16) AS UBIGINT), md5_number_lower({x})) END"


def _made(*parts: str) -> str:
    """The id of a row whose record has none: the same record always gives the same one."""
    return "md5_number_lower(concat_ws('|', $pid, " + ", ".join(parts) + "))"


_AT = "CAST(round(ts*1e6) AS BIGINT)"
_ID = f"coalesce({_ref('work')}, CASE WHEN kind='request' THEN {_ref('trace')} END, {_made('ts', 'kind', 'operation', 'ms')})"
_COUNTERS = """vol_switches_count, invol_switches_count, minor_faults_count, major_faults_count, read_logical_bytes,
      write_logical_bytes, read_physical_bytes, write_physical_bytes, write_cancelled_bytes"""
_MARK = " ".join(f"WHEN contains(message, '{text}') THEN '{mark}'" for text, mark in MARKS)
_THREADS = """'[{"name":"VARCHAR","thread_kind":"VARCHAR","cpu_ms":"DOUBLE","in_work_cpu_ms":"DOUBLE"}]'"""
_CPU_FRAMES_MAP = """CASE WHEN json_type(frames)='OBJECT' THEN from_json(frames, '"MAP(VARCHAR, VARCHAR)"') END"""
_CLIENT_FRAMES_MAP = """from_json(frames, '"MAP(VARCHAR, STRUCT(h BIGINT[], \\"max\\" DOUBLE))"')"""
CLIENT_T_MAX_S = 32_503_680_000
CLIENT_APP_KB_MAX = 9_000_000_000_000_000
_CLIENT_T = f"t>=0 AND t<={CLIENT_T_MAX_S}"
_CLIENT_APP_BYTES = f"CASE WHEN mem.app_kb>=0 AND mem.app_kb<={CLIENT_APP_KB_MAX} THEN mem.app_kb*1024 END"
_FRAMES = "list_transform(s.frames, x -> coalesce(map_extract(fmap, x)[1], x))"
_STACK_ID = f"md5_number_lower(array_to_string({_FRAMES}, chr(10)))"


def name_told(base: str, area: str = "") -> str:
    """What a file is called in the log and in the index: its name if the server or git gave it, else its kind only.
    The same answer as ``_name_sql`` has for the watcher's lines, for a record that names a file itself."""
    if base in KNOWN_FILES or base == "manifest.json" or base.removesuffix(".lock") in KNOWN_FILES:
        return base
    if not base:
        return "(folder)"
    if area == "catalogue" and base.endswith(".parquet"):
        return base         # a table of the server's own; anywhere else the name can be anybody's
    for form, label in _NAME_FORMS:
        if form.search(base):
            return label
    kind = _SUFFIX_FORM.search(base)
    return "other*" + (kind[1] if kind is not None else "")


def _name_sql() -> str:
    """``name_told``, of the columns ``base`` and ``area``."""
    kinds = " ".join(f"WHEN regexp_matches(base, '{rx}') THEN '{label}'" for rx, label in _NAME_KINDS)
    return (f"CASE WHEN base='' THEN '(folder)' WHEN area='catalogue' AND base LIKE '%.parquet' THEN base "
            f"WHEN base='manifest.json' OR regexp_replace(base, '\\.lock$', '') IN {quoted(KNOWN_FILES)} THEN base {kinds} "
            f"ELSE 'other*' || regexp_extract(base, '{_SUFFIXES}', 1) END")


def _watcher_sql() -> str:
    """The file watcher's debug lines. The data folder is the one the server's own monitor database lies in,
    by a line of the same segment, else ``$root``. Each distinct text is parsed once; none is kept."""
    hidden = r"regexp_matches(rel, '(^|/)\.')"
    memory, spool = chatstore.MEMORY, chatstore.PENDING_CAPTURE
    return f"""INSERT INTO fs_events
    WITH lines AS (SELECT DISTINCT message FROM raw WHERE logger='watchdog.observers.inotify_buffer'),
    parsed AS (SELECT message, regexp_extract(message,
        'src_path=b[''"](.*?)[''"], wd=-?\\d+, mask=([A-Z_|0-9x]+), cookie=\\d+, name=[''"](.*?)[''"]>', ['path', 'mask', 'base']) AS e FROM lines),
    home AS (SELECT coalesce(min(e.path[:-length('monitor/monitor.sqlite-wal')-1]), $root) AS folder
        FROM parsed WHERE e.path LIKE '%/monitor/monitor.sqlite-wal'),
    placed AS (SELECT message, e.mask AS mask, e.base AS base, folder<>'' AND starts_with(e.path, folder) AS inside,
        CASE WHEN folder<>'' AND starts_with(e.path, folder) THEN substr(e.path, length(folder)+1) ELSE '' END AS rel FROM parsed, home WHERE e.mask<>''),
    named AS (SELECT *, string_split(rel, '/') AS parts, CASE
        WHEN starts_with(rel, '.catalogue') THEN 'catalogue' WHEN starts_with(rel, '{GIT_BACKUP_FOLDER}/') THEN 'git-backup'
        WHEN starts_with(rel, 'monitor/') THEN 'monitor' WHEN starts_with(rel, 'terminal/') THEN 'terminal'
        WHEN contains(rel, '/{chatstore.CHATS}/') THEN 'chats' WHEN inside AND NOT contains(rel, '/') THEN 'ledgers'
        WHEN {hidden} THEN 'hidden' ELSE 'other' END AS area FROM placed),
    judged AS (SELECT message, area, {_name_sql()} AS name, mask,
        coalesce(inside AND regexp_matches(mask, '{_CHANGES}') AND NOT contains(mask, 'IN_ISDIR')
          AND parts[-1]<>'' AND parts[1] NOT IN {quoted(_IGNORED)} AND NOT {hidden}
          AND NOT (parts[1]='{chatstore.PROJECTS}' AND (coalesce(parts[3], '')='{memory}' OR coalesce(parts[5], '') IN ('{memory}', '{spool}')))
          AND NOT regexp_matches(rel, '(~|\\.swp|\\.swo|\\.tmp|\\.lock)$') AND NOT contains(parts[-1], 'sqlite'), false) AS is_record_change,
        TRY_CAST(regexp_extract(rel, '^\\.catalogue/v(\\d+)', 1) AS INTEGER) AS version FROM named)
    SELECT {_AT}, j.area, j.name, j.mask, j.is_record_change, j.version, $seg
    FROM raw JOIN judged j USING (message) WHERE logger='watchdog.observers.inotify_buffer' ORDER BY ts"""


# Two old lines of one child give the same start to a few microseconds; a tmux line follows its child's exit at once.
SAME_START_S = 0.001
TMUX_LINE_AFTER_S = 0.05

#: What to run on the lines of one segment, in ``raw``. Parameters: $pid, $seg, $name, $root.
STEPS = [
    f"""INSERT INTO work_events BY NAME
    SELECT {_ID} AS work_id, coalesce(slice, 0) AS slice, coalesce(partial, false) AS is_partial,
      coalesce({_ref('parent_work')}, CASE WHEN work IS NULL AND kind<>'request' THEN {_ref('trace')} END) AS parent_work_id,
      {_ref('cause_work')} AS cause_work_id, {_ref('root_work')} AS root_work_id, kind AS record_kind,
      coalesce(work_kind, CASE WHEN kind IN ('request', 'loop') THEN kind END) AS work_kind, owner,
      coalesce(CASE kind WHEN 'request' THEN method || ' ' || route WHEN 'loop' THEN 'loop:' || operation
        WHEN 'process_table' THEN 'scan:' || operation WHEN 'hook' THEN 'hook:' || tool
        WHEN 'work' THEN CASE WHEN work_kind='rebuild' THEN '{REBUILD_KEY}' ELSE owner END END, kind) AS owner_key,
      thread_kind, result, after_parent AS is_after_parent, children_open_count, folded_tasks_count, $pid AS server_pid,
      CAST(round(started_ts*1e6) AS BIGINT) AS server_started_us, {_AT} AS ended_at_us, mono_ns, schema AS record_schema,
      coalesce(ms, held_s*1000) AS ms, coalesce(cpu_ms, worker.thread_cpu_ms) AS cpu_ms,
      CASE WHEN cpu_ms IS NOT NULL THEN 'work' WHEN worker.thread_cpu_ms IS NOT NULL THEN 'last_pool_job' END AS cpu_scope,
      cpu_tree_ms, steps_count, runq_ms, coalesce(pool_queue_ms, CASE WHEN worker.entered_ms IS NOT NULL AND worker.queued_ms IS NOT NULL
        THEN round(greatest(0, worker.entered_ms-worker.queued_ms), 3) END) AS pool_queue_ms,
      lock_wait_ms, file_wait_ms, notify_wait_ms, child_wait_ms, child_count, waits_cut_count, {_COUNTERS}, read_calls_count, write_calls_count,
      method, route, operation, status, complete AS is_complete, failed AS is_failed, headers_ms, dispatch_ms, body_bytes, sql_rows,
      response_rows, known_agents, active_agents_60s, tool, event, reason, attempt, fails, delivered AS is_delivered,
      chats_count, sources, tables_count, chat_tables_reason, chat_tables_written, $seg AS segment_id
    FROM raw WHERE kind IN ('request', 'loop', 'work', 'process_table', 'delivery', 'hook', 'backoff')""",
    # A catalogue version, a rebuild of the views, a start job: old records have only the line that says it is done.
    f"""INSERT INTO work_events BY NAME
    SELECT {_made('ts', 'message')} AS work_id, 0 AS slice, false AS is_partial, 'log' AS record_kind,
      CASE logger WHEN 'sp.catalogue' THEN 'task' WHEN 'sp.db' THEN 'rebuild' ELSE 'start' END AS work_kind, job AS owner_key,
      $pid AS server_pid, {_AT} AS ended_at_us, $seg AS segment_id
    FROM (SELECT ts, logger, message, CASE WHEN message='catalogue version written' THEN 'catalogue:write' ELSE
        map_extract(MAP {{{", ".join(f"'{k}': '{v}'" for k, v in {"views_rebuilt": REBUILD_KEY, **_START_JOBS}.items())}}}, CASE {_MARK} END)[1] END AS job
      FROM raw WHERE kind='log' AND level<>'DEBUG' AND logger IN ('sp.catalogue', 'sp.db', 'sp.server')) WHERE job IS NOT NULL""",
    # A new record of a rebuild and the line are one rebuild. Either can be in the segment that came first.
    f"DELETE FROM work_events WHERE work_id IN ({recorded_rebuilds_sql('work_events', 'work_events', 'l.segment_id=$seg OR r.segment_id=$seg')})",
    # Old records copy a rebuild stage into every slow request beside it. One row a stage, from the first segment by
    # name that has it, whatever order the segments came in, under the name and kind that new records give it.
    f"""CREATE OR REPLACE TEMP TABLE stage AS
    SELECT {_made('s.stage', 's.wall_ms', 's.thread_cpu_ms')} AS id, any_value(s.stage) AS stage, any_value(s.wall_ms) AS ms,
      any_value(s.thread_cpu_ms) AS cpu_ms, min(CAST(round((ts-ms/1000+s.finished_ms/1000)*1e6) AS BIGINT)) AS done
    FROM (SELECT ts, ms, unnest(rebuild_stages) AS s FROM raw WHERE kind='request' AND len(rebuild_stages)>0)
    WHERE s.finished_ms IS NOT NULL AND s.wall_ms IS NOT NULL GROUP BY id""",
    """DELETE FROM work_events WHERE record_kind='rebuild_stages' AND work_id IN (SELECT id FROM stage)
      AND segment_id IN (SELECT segment_id FROM index_segments WHERE name>$name)""",
    f"""INSERT INTO work_events BY NAME
    SELECT id AS work_id, 0 AS slice, false AS is_partial, 'rebuild_stages' AS record_kind, 'stage' AS work_kind,
      coalesce(map_extract(MAP {{{", ".join(f"'{k}': '{v}'" for k, v in REBUILD_STAGES.items())}}}, stage)[1], 'rebuild:' || stage) AS owner_key, $pid AS server_pid, done AS ended_at_us, ms, cpu_ms,
      CASE WHEN cpu_ms IS NOT NULL THEN 'work' END AS cpu_scope, $seg AS segment_id
    FROM stage WHERE id NOT IN (SELECT work_id FROM work_events WHERE record_kind='rebuild_stages')""",
    # The edges of a work; an old request has two sums instead, and no `waits`.
    f"""INSERT INTO wait_edges BY NAME
    SELECT id AS work_id, slice, w.wait_kind AS wait_kind, w.resource AS resource, {_ref('w.holder_work')} AS holder_work_id,
      w.holder_owner AS holder_owner, w.holder_pid AS holder_pid, w.wait_ms AS wait_ms,
      CAST(round((ts-ms/1000+w.started_ms/1000)*1e6) AS BIGINT) AS wait_started_us, {_AT} AS ended_at_us, $seg AS segment_id
    FROM (SELECT {_ID} AS id, coalesce(slice, 0) AS slice, ts, ms, unnest(waits) AS w
      FROM raw WHERE kind IN ('request', 'loop', 'work') AND len(waits)>0) WHERE w.wait_kind IS NOT NULL AND w.wait_ms IS NOT NULL
    UNION ALL BY NAME SELECT id AS work_id, 0 AS slice, wait_kind, resource, wait_ms, {_AT} AS ended_at_us, $seg AS segment_id
    FROM (SELECT {_ID} AS id, ts, 'lock' AS wait_kind, 'view' AS resource, view_wait_ms AS wait_ms FROM raw WHERE kind='request' AND waits IS NULL
      UNION ALL SELECT {_ID}, ts, 'file', NULL, file_lock_wait_ms FROM raw WHERE kind='request' AND waits IS NULL) WHERE wait_ms>0""",
    f"""INSERT INTO work_stages
    SELECT id, stage, part_ms, $seg FROM (
      SELECT {_ID} AS id, 'agent_links' AS stage, agent_links_ms AS part_ms FROM raw WHERE kind='request'
      UNION ALL SELECT {_ID}, 'pid_walk', pid_walk.ms FROM raw WHERE kind='request'
      UNION ALL SELECT {_ID}, 'view_hold', view_hold_ms FROM raw WHERE kind='request') WHERE part_ms>0
    UNION ALL SELECT id, stage, part_ms, $seg FROM (
      SELECT {_ID} AS id, unnest(map_keys(stages)) AS stage, unnest(map_values(stages)) AS part_ms FROM raw WHERE kind='delivery')
      WHERE part_ms IS NOT NULL""",
    # A child has two lines, when it is spawned and when it ends, and its start in both joins them: the same number, so
    # two children started within a millisecond stay two. Older lines have only their moment and the time since the
    # start: moment - ms, the same to a few microseconds unless the machine was busy, and only they are joined loosely.
    # A half whose other half is in another segment stays as it is here: child_runs_sql() joins them, by the same
    # _SAME_CHILD and the moment, and by the server's life, which is one inside a segment.
    f"""CREATE OR REPLACE TEMP TABLE child AS
    SELECT row_number() OVER () AS n, coalesce(work, trace) AS w, {_ref('coalesce(work, trace)')} AS work_id, ts, coalesce(spawned_ts, ts-ms/1000) AS began,
      CASE WHEN spawned_ts IS NULL THEN {SAME_START_S} ELSE 0 END AS loose_s, spawned_ts, tool, executable, operation, git_subcommand,
      CASE WHEN git_repo IS NOT NULL THEN md5_number_lower(git_repo) END AS target_key, ms, coalesce(exit_code, status) AS exit_code, phase,
      cpu_user_ms, cpu_system_ms, {_COUNTERS}, io_missed
    FROM raw WHERE kind='subprocess' AND executable IS NOT NULL AND phase IN ('spawn', 'exit')""",
    f"""CREATE OR REPLACE TEMP TABLE pair AS
    SELECT s.n AS spawn_n, e.n AS exit_n, s.ms AS spawn_ms FROM (SELECT * FROM child WHERE phase='spawn') s
    ASOF JOIN (SELECT * FROM child WHERE phase='exit' AND tool IS NULL) e
      ON {_same(_SAME_CHILD)} AND s.began<=e.began+e.loose_s
    WHERE abs(s.began-e.began)<=e.loose_s QUALIFY row_number() OVER (PARTITION BY e.n ORDER BY abs(s.began-e.began), s.n)=1""",
    f"""INSERT INTO child_records BY NAME
    WITH command AS (SELECT c.n, t.operation FROM (SELECT n, coalesce(w, '') AS w, ts FROM child WHERE phase='exit' AND executable='tmux' AND tool IS NULL) c
      ASOF JOIN (SELECT coalesce(trace, '') AS w, ts, operation FROM raw WHERE kind='tmux') t ON c.w=t.w AND c.ts<=t.ts WHERE t.ts-c.ts<{TMUX_LINE_AFTER_S})
    SELECT work_id, $pid AS server_pid, tool IS NOT NULL AS is_from_hook, executable,
      coalesce(child.operation, git_subcommand, command.operation) AS operation, target_key, {_AT} AS ended_at_us, spawn_ms, ms, exit_code,
      cpu_user_ms, cpu_system_ms, {_COUNTERS}, io_missed AS is_io_missed, spawned_ts, $seg AS segment_id
    FROM child LEFT JOIN pair ON exit_n=n LEFT JOIN command USING (n) WHERE phase='exit'
    UNION ALL BY NAME SELECT work_id, $pid AS server_pid, tool IS NOT NULL AS is_from_hook, executable,
      coalesce(operation, git_subcommand) AS operation, target_key, {_AT} AS ended_at_us, ms AS spawn_ms, spawned_ts, $seg AS segment_id
    FROM child WHERE phase='spawn' AND n NOT IN (SELECT spawn_n FROM pair)""",
    _watcher_sql(),
    f"""INSERT INTO server_snapshots BY NAME
    SELECT {_AT} AS at_us, $pid AS server_pid, kind AS record_kind, source, span_s*1000 AS span_ms, version AS code_version,
      coalesce(cpu_pct, system_cpu_pct) AS cpu_pct, memory_pct, process_cpu_pct, CAST(coalesce(rss_bytes, rss_mb*1048576) AS BIGINT) AS rss_bytes,
      CAST(peak_mb*1048576 AS BIGINT) AS peak_bytes, vm_bytes, swap_bytes, cpu_user_s*1000 AS cpu_user_ms, cpu_system_s*1000 AS cpu_system_ms,
      allocated_blocks_count, gc_collections_count, gc_collected_count, coalesce(threads_count, TRY_CAST(threads AS INTEGER)) AS threads_count,
      coalesce(fds_count, open_files) AS fds_count, child_processes, asyncio_tasks, python_threads, loop_cpu_ms, loop_named_cpu_ms,
      loop_steps_count, observer_cpu_ms, dropped_records_count, projects_count, chats_count, chat_bytes_total, chat_bytes_max, tabs_count,
      data_changes_count, psi_cpu_some_pct, psi_io_some_pct, psi_memory_some_pct, $seg AS segment_id
    FROM raw WHERE kind IN ('resources', 'snapshot')""",
    f"""INSERT INTO thread_cpu
    SELECT {_AT}, $pid, kind, t.name, t.thread_kind, t.cpu_ms, t.in_work_cpu_ms, $seg FROM (
      SELECT ts, kind, unnest(from_json(threads, {_THREADS})) AS t FROM raw WHERE kind IN ('snapshot', 'cpu') AND json_type(threads)='ARRAY')""",
    f"""INSERT INTO censuses BY NAME
    SELECT {_AT} AS at_us, $pid AS server_pid, rule, CAST(rss_bytes AS BIGINT) AS rss_bytes, slope_mb_per_h, slope_r2, slope_minutes_count,
      listing_ms, ms, objects_count, types_cut_count, $seg AS segment_id FROM raw WHERE kind='census'""",
    f"""INSERT INTO census_types BY NAME
    SELECT {_AT} AS at_us, $pid AS server_pid, t.type AS type, t.objects_count AS objects_count, $seg AS segment_id
    FROM (SELECT ts, unnest(types) AS t FROM raw WHERE kind='census') WHERE t.type IS NOT NULL AND t.objects_count IS NOT NULL""",
    # Its place among the steps does not matter to child_runs: children across segments are joined when they are asked for.
    f"""INSERT OR IGNORE INTO server_starts BY NAME
    SELECT $pid AS server_pid, CAST(round(coalesce(started_ts, ts)*1e6) AS BIGINT) AS started_at_us, 'start' AS record_kind, version AS code_version, python, platform, loop, switch_interval_ms,
      cpu_count, clock_tick_ms, page_bytes, linux_counters AS is_linux_counters, ms,
      list_transform(phases, p -> {_ref('p')}) AS phase_work_ids, supervisor_wait_ms, launcher_ms, $seg AS segment_id FROM raw WHERE kind='start'
    UNION ALL BY NAME SELECT $pid AS server_pid, {_AT} AS started_at_us, 'log' AS record_kind, $seg AS segment_id
    FROM raw WHERE kind='log' AND logger='uvicorn.error' AND contains(message, 'Application startup complete')""",
    f"""INSERT INTO log_marks
    SELECT {_AT}, $pid, level, logger, CASE WHEN logger='sp.sysmon'
      THEN 'machine: ' || regexp_extract(message, '^monitor: ([A-Z][A-Za-z ]+?)(?::| — )', 1) {_MARK} END, $seg
    FROM raw WHERE kind='log' AND level<>'DEBUG' AND logger IS NOT NULL AND message<>'req'""",
    f"""INSERT INTO open_works BY NAME
    SELECT {_AT} AS at_us, $pid AS server_pid, {_ref('w.work')} AS work_id, w.owner AS owner, w.work_kind AS work_kind, w.thread_kind AS thread_kind,
      CAST(w.age_ms AS BIGINT) AS age_ms, w.cpu_ms AS cpu_ms, w.waiting_kind AS waiting_kind, {_ref('w.waiting_on_work')} AS waiting_on_work_id,
      works_cut_count, $seg AS segment_id
    FROM (SELECT ts, works_cut_count, unnest(works) AS w FROM raw WHERE kind='open_works') WHERE w.work IS NOT NULL AND w.age_ms IS NOT NULL""",
    f"""INSERT INTO ws_events BY NAME
    SELECT {_AT} AS at_us, $pid AS server_pid, {_ref('work')} AS work_id, phase, route, first_frame_ms, ms, frames_out_count, frames_in_count,
      bytes_out, bytes_in, send_queue_max_bytes, close_code, $seg AS segment_id FROM raw WHERE kind='ws' AND work IS NOT NULL AND phase IS NOT NULL""",
    f"""INSERT INTO cpu_windows
    SELECT {_AT}, $pid, span_s*1000, samples_count, mode, switch_interval_ms, lag_ms.p50, lag_ms.p95, lag_ms.max, $seg FROM raw WHERE kind='cpu'""",
    f"""INSERT OR IGNORE INTO stack_texts
    SELECT DISTINCT ON (id) {_STACK_ID} AS id, {_FRAMES} FROM (SELECT {_CPU_FRAMES_MAP} AS fmap, unnest(stacks) AS s FROM raw WHERE kind='cpu') WHERE s.frames IS NOT NULL""",
    f"""INSERT INTO cpu_stacks BY NAME
    SELECT {_AT} AS at_us, $pid AS server_pid, {_ref('s.work')} AS work_id, s.owner AS owner, s.thread_kind AS thread_kind, {_STACK_ID} AS stack_id,
      s.weight_ms AS weight_ms, $seg AS segment_id FROM (SELECT ts, {_CPU_FRAMES_MAP} AS fmap, unnest(stacks) AS s FROM raw WHERE kind='cpu') WHERE s.frames IS NOT NULL""",
    f"""INSERT INTO file_rereads BY NAME
    SELECT {_AT} AS at_us, $pid AS server_pid, span_s*1000 AS span_ms, r.work_owner AS work_owner, r.file AS file, r.opens_count AS opens_count,
      r.unchanged_opens_count AS unchanged_opens_count, r.files_count AS files_count, r.unchanged_bytes AS unchanged_bytes, $seg AS segment_id
    FROM (SELECT ts, span_s, unnest(rows) AS r FROM raw WHERE kind='reread')
    WHERE r.file IS NOT NULL AND r.opens_count IS NOT NULL AND r.unchanged_opens_count IS NOT NULL AND r.unchanged_bytes IS NOT NULL""",
    f"""INSERT INTO client_minutes
    SELECT {_AT}, t*1000000, $pid, schema, "where",
      longtasks.n, longtasks.ms, longtasks."max",
      errors.js, errors."fetch", errors.xterm,
      mem.heap, mem.heap_limit, {_CLIENT_APP_BYTES},
      "self".ms, "self".events, $seg
    FROM raw WHERE kind='client' AND {_CLIENT_T}""",
    f"""INSERT INTO client_routes
    SELECT {_AT}, t*1000000, $pid, r.key,
      r.value.active_ms, r.value.frames, r.value.frames_over_50, r.value.frames_over_200, r.value.frame_max_ms,
      r.value.longtasks, r.value.longtask_ms, r.value.longtask_max_ms, $seg
    FROM (SELECT ts, t, unnest(map_entries(routes)) AS r FROM raw WHERE kind='client' AND {_CLIENT_T}) WHERE r.key IS NOT NULL""",
    f"""INSERT INTO client_api
    SELECT {_AT}, t*1000000, $pid, a.key,
      a.value.n, a.value.ms, a.value."max", a.value.failed, $seg
    FROM (SELECT ts, t, unnest(map_entries(api)) AS a FROM raw WHERE kind='client' AND {_CLIENT_T}) WHERE a.key IS NOT NULL""",
    f"""INSERT INTO client_frames
    SELECT {_AT}, t*1000000, $pid, f.key, f.value.h, f.value."max", $seg
    FROM (SELECT ts, t, unnest(map_entries({_CLIENT_FRAMES_MAP})) AS f FROM raw WHERE kind='client' AND {_CLIENT_T} AND json_type(frames)='OBJECT')
    WHERE f.key IS NOT NULL""",
]

# ---------------------------------------------------------------- a finished life

#: The routes a terminal's screen waits for.
TERMINAL_ROUTES = [f"GET /api/terminal/{r}" for r in ("sessions", "tabs", "sessions/{sid}/pos", "drafts", "restore")] + [
    "POST /api/terminal/sessions/{sid}/capture"]
#: The first minutes of a life are its start, not its price.
SETTLE_S = 600
HARM_P95_MS = 5000
HARM_WINDOW_MINUTES = 5
HARM_MIN_REQUESTS = 10

#: The lives that are over and not stored yet.
FINISHED_LIVES = f"""CREATE OR REPLACE TEMP TABLE finished AS
    SELECT * FROM (SELECT server_pid, started_at_us, lead(started_at_us) OVER (ORDER BY started_at_us) AS ended_at_us, code_version FROM ({starts_sql()}))
    WHERE ended_at_us IS NOT NULL"""


def called_sql(lives: str, works: str) -> str:
    """The finished works of each life of ``lives``."""
    return f"""SELECT f.server_pid, f.started_at_us, w.record_kind, w.owner_key, w.ms, w.cpu_ms, w.cpu_scope, w.ended_at_us
    FROM {works} w JOIN {lives} f ON w.ended_at_us>=f.started_at_us AND w.ended_at_us<f.ended_at_us
    WHERE NOT w.is_partial AND w.ms IS NOT NULL AND w.record_kind IN ('request', 'loop', 'work')"""


def prices_sql(called: str) -> str:
    """The rows of ``life_route_prices`` for the works of ``called``."""
    return f"""SELECT server_pid, started_at_us, record_kind, owner_key, count(*) AS calls, median(ms) AS p50_ms, quantile_disc(ms, 0.95) AS p95_ms,
      median(cpu_ms) FILTER (cpu_scope='work') AS p50_cpu_ms
    FROM {called} WHERE ended_at_us>=started_at_us+{SETTLE_S * 1_000_000} GROUP BY ALL"""


def harm_sql(lives: str, called: str) -> str:
    """The rows of ``server_lives`` for ``lives``."""
    return f"""WITH harm AS (SELECT server_pid, started_at_us, minute FROM (
        SELECT server_pid, started_at_us, ended_at_us//60000000+o AS minute, ms FROM {called}, range(0, {HARM_WINDOW_MINUTES}) t(o) WHERE owner_key IN {quoted(TERMINAL_ROUTES)})
      WHERE minute*60000000>=started_at_us+{SETTLE_S * 1_000_000} GROUP BY ALL HAVING count(*)>={HARM_MIN_REQUESTS} AND quantile_disc(ms, 0.95)>{HARM_P95_MS})
    SELECT f.server_pid, f.started_at_us, f.ended_at_us, f.code_version,
      (SELECT count(*) FROM harm h WHERE h.server_pid=f.server_pid AND h.started_at_us=f.started_at_us AND h.minute*60000000<f.ended_at_us) AS harm_minutes FROM {lives} f"""


STORE_LIVES = [
    """DELETE FROM finished f WHERE EXISTS (SELECT 1 FROM server_lives l WHERE l.server_pid=f.server_pid AND l.started_at_us=f.started_at_us)""",
    f"CREATE OR REPLACE TEMP TABLE called AS {called_sql('finished', f'({works_sql()})')}",
    f"INSERT INTO life_route_prices {prices_sql('called')}",
    f"INSERT INTO server_lives {harm_sql('finished', 'called')}",
]
