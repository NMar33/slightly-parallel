"""Questions to the index over the Ultra-log: the marts, the guards, the issue.

A mart is one query over the views that ``prepare`` makes on a connection of
``ultraindex.fresh``. What depends on the machine or the moment is a session
variable, never text of a query: the period, the offset of local time, the
processors. A mart answers moments as epoch microseconds, in columns that end
in ``_us``: whoever prints them turns them into local time.

A long work is one row of ``works``: it counts once, and its slices are added
up. A number that was not measured is NULL and leaves its row out of a share or
a law; in ``decomposition`` it stays in the part nobody named.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from . import ultraindex
from . import ultraindex_schema as schema
from .census import CENSUS_CEILING_MB, CENSUS_MB_PER_H, CENSUS_MIN_MINUTES, CENSUS_R2, CENSUS_WINDOW_MINUTES
from .ultraindex_schema import SETTLE_S, TERMINAL_ROUTES, quoted

#: The calls of an open screen, for whoever makes them again (scripts/perf): those it repeats by itself, and those of its
#: pages. The words in braces are filled in by the caller. TAB_CALLS are the two the daily replay counts one by one.
TAB_CALLS = ("GET /api/terminal/tabs", "GET /api/terminal/sessions")
POLL_CALLS = (*TAB_CALLS, *(f"GET /api/{path}" for path in (
    "terminal/sessions?fresh=true", "terminal/limit", "terminal/usage", "terminal/restore", "terminal/state", "terminal/services", "terminal/groups",
    "terminal/drafts", "terminal/sessions/{tab}/excerpts", "agents/{agent}/membership", "agents/ping-status", "messages/waiting", "sessions?agent_id={agent}",
    "time/running", "time/summary", "usage/limits", "health")))
#: Repeated by the screen too, and not made by the bench: its series would no longer compare with the ones before.
UNBENCHED_POLL_CALLS = ("GET /api/terminal/sessions/{tab}/pos", "GET /api/monitor/now", "GET /api/time/auto", "POST /api/messages/inbox")
PAGE_CALLS = tuple(f"GET /api/{path}" for path in (
    "boards", "tasks?project={project}&limit=2000", "tasks/lanes?project={project}", "tasks/mentions/summary?project={project}",
    "tasks/status-since?project={project}", "tasks/notes/summary?project={project}", "tasks/evidence/summary?project={project}",
    "tasks/links?project={project}", "snapshot", "sessions?limit=100", "agents/profiles?project={project}", "agents/links?project={project}",
    "agents/groups?project={project}", "agents/{agent}/profile", "agent/{agent}", "project/{project}", "projects/folders",
    "tasks/timeline?project={project}&window=7d&limit=0", "tasks/mentions/by-agent?project={project}", "time-entries?project={project}&limit=1000"))
#: The routes the screen asks for by itself, again and again, as the log names them. When a page begins to poll another
#: route, add it here and its call above: nothing else finds out.
POLLED_ROUTES = [f"GET /api/{r}" for r in (
    "terminal/sessions", "terminal/tabs", "terminal/sessions/{sid}/pos", "messages/waiting", "terminal/drafts", "monitor/now", "sessions",
    "time/auto", "terminal/services")] + ["POST /api/messages/inbox"]
#: The routes a person at the screen waits for.
SCREEN_ROUTES = sorted({*TERMINAL_ROUTES, "POST /api/terminal/restore", "GET /api/sessions/turns", *(r for r in POLLED_ROUTES if r.startswith("GET"))})

CPU_CORE_PCT = 120              # percent of one core, over five minutes
AGE_MS = 60_000
JUMP_RATIO, JUMP_CLOSE_RATIO, JUMP_MIN_MS, JUMP_MIN_CALLS, HEALTHY_LIVES = 2, 1.25, 50, 100, 5
BUDGET_P50_MS, BUDGET_MIN_CALLS = 1000, 10
START_P95_MS, START_MIN_REQUESTS, START_JOB_S, START_WATCH_S = 5000, 10, 300, 3600
EPISODE_GAP_MINUTES = 15
SLOW_MS = 300
EDGE_MIN_MS, CHAIN_DEPTH_MAX, ROOT_PASSES_AT_MOST = 20, 8, 0.2
SCALE_MIN_POINTS, SCALE_MIN_SPAN, SCALE_LIMIT_MS = 8, 2, 1000
BURST_MIN = 3
CLIENT_STALL_MS, CLIENT_LONGTASK_MIN_MS = 200, 500
SERVER_FAST_P95_MS, SERVER_FAST_MAX_MS = 500, 2000
PAGE_BYTES = 4096
S = 1_000_000                   # microseconds

VIEWS = f"""
-- Cut at the end of the period before the slices are added up: a question about the past knows nothing later.
CREATE OR REPLACE TEMP VIEW events AS SELECT * FROM now_work_events WHERE ended_at_us<getvariable('until_us');
CREATE OR REPLACE TEMP VIEW all_works AS {schema.works_sql('events')};
CREATE OR REPLACE TEMP VIEW works AS SELECT * FROM all_works WHERE ended_at_us>=getvariable('from_us');
CREATE OR REPLACE TEMP VIEW requests AS SELECT *, ended_at_us/1e6 AS ts, ended_at_us/1e6-ms/1000 AS t0 FROM works WHERE record_kind='request' AND ms IS NOT NULL;
-- The children of the period, each under the work that started it. Whoever needs no work around a stage asks this one: it is far cheaper.
CREATE OR REPLACE TEMP VIEW own_children AS SELECT * FROM now_child_runs WHERE ended_at_us>=getvariable('from_us') AND ended_at_us<getvariable('until_us');
-- A child that a stage started is counted for the work around its stages, and one of a request's job for the request, as
-- the records say it of a child that no stage started: the children of one request stay together.
CREATE OR REPLACE TEMP VIEW children AS WITH RECURSIVE
  stages AS (SELECT DISTINCT work_id, parent_work_id, root_work_id FROM events WHERE work_kind='stage' AND parent_work_id IS NOT NULL),
  up AS (SELECT work_id AS stage_id, parent_work_id AS at_id, root_work_id FROM stages WHERE work_id IN (SELECT work_id FROM now_child_runs)
    UNION ALL SELECT stage_id, s.parent_work_id, s.root_work_id FROM up JOIN stages s ON s.work_id=at_id),
  -- Through one list: DuckDB takes what a recursion gives for more rows than there are children, and would keep all the children in memory to join the two.
  around AS (SELECT unnest(list({{'stage_id': stage_id, 'around_id': CASE WHEN at_id IN (SELECT work_id FROM events WHERE work_kind='pool')
      AND root_work_id IN (SELECT work_id FROM events WHERE record_kind='request') THEN root_work_id ELSE at_id END}}), max_depth := 2) FROM up WHERE at_id NOT IN (SELECT work_id FROM stages))
  SELECT c.* REPLACE (coalesce(around_id, c.work_id) AS work_id) FROM own_children c LEFT JOIN around ON stage_id=c.work_id;
CREATE OR REPLACE TEMP VIEW snapshots AS SELECT * FROM now_server_snapshots WHERE at_us>=getvariable('from_us') AND at_us<getvariable('until_us');
CREATE OR REPLACE TEMP VIEW changes AS SELECT *, at_us//60000000 AS minute FROM now_fs_events WHERE at_us>=getvariable('from_us') AND at_us<getvariable('until_us');
CREATE OR REPLACE TEMP VIEW logged AS SELECT minute FROM changes UNION SELECT at_us//60000000 FROM snapshots
  UNION SELECT ended_at_us//60000000 FROM works UNION SELECT ended_at_us//60000000 FROM own_children;
CREATE OR REPLACE TEMP VIEW client_pages AS SELECT minute_us//60000000 AS minute, route, sum(coalesce(active_ms, 0)) AS active_ms,
    CAST(sum(coalesce(frames_count, 0)) AS BIGINT) AS frames_count, CAST(sum(coalesce(frames_over_50_count, 0)) AS BIGINT) AS frames_over_50_count,
    CAST(sum(coalesce(frames_over_200_count, 0)) AS BIGINT) AS frames_over_200_count, max(frame_max_ms) AS frame_max_ms,
    CAST(sum(coalesce(longtasks_count, 0)) AS BIGINT) AS longtasks_count, sum(coalesce(longtask_ms, 0)) AS longtask_ms, max(longtask_max_ms) AS longtask_max_ms
  FROM now_client_routes WHERE minute_us>=getvariable('from_us') AND minute_us<getvariable('until_us') GROUP BY 1, 2;
-- Every life up to the end of the period, the running one too.
CREATE OR REPLACE TEMP VIEW lives AS SELECT server_pid, started_at_us, least(coalesce(lead(started_at_us) OVER (ORDER BY started_at_us), getvariable('until_us')),
  getvariable('until_us')) AS ended_at_us, code_version, cpu_count FROM ({schema.starts_sql('now_server_starts')}) WHERE started_at_us<getvariable('until_us');
CREATE OR REPLACE TEMP VIEW lives_in_period AS SELECT * FROM lives WHERE ended_at_us>getvariable('from_us');
-- The stored prices, and those of a life that is not over or was cut by the end of the period.
CREATE OR REPLACE TEMP VIEW prices AS WITH
  stored AS (SELECT * FROM server_lives WHERE ended_at_us<=getvariable('until_us')),
  pending AS MATERIALIZED (SELECT * FROM lives l WHERE NOT EXISTS (SELECT 1 FROM stored s WHERE s.server_pid=l.server_pid AND s.started_at_us=l.started_at_us)),
  -- Before the slices are added up, or the whole log would be: the recent rows, and every slice, so that no work is cut.
  recent_events AS (SELECT * FROM events WHERE ended_at_us>=(SELECT min(started_at_us) FROM pending) OR is_partial OR slice>0),
  recent AS ({schema.works_sql('recent_events')}),
  called AS MATERIALIZED ({schema.called_sql('pending', 'recent')}),
  harmed AS ({schema.harm_sql('pending', 'called')})
  SELECT p.*, s.harm_minutes FROM life_route_prices p JOIN stored s USING (server_pid, started_at_us)
  UNION ALL SELECT p.*, h.harm_minutes FROM ({schema.prices_sql('called')}) p JOIN harmed h USING (server_pid, started_at_us);
"""


@dataclass(frozen=True)
class Mart:
    name: str
    words: str
    sql: str


@dataclass(frozen=True)
class Part:
    """One kind of candidate of the issue; ``unit`` is that of its ``number``."""

    unit: str
    words: str
    sql: str


# ---------------------------------------------------------------- guards


def _episodes(source: str) -> str:
    """Firing minutes (minute, v) as episodes: a longer gap starts a new one."""
    return f"""gaps AS (SELECT minute, v, minute-lag(minute) OVER (ORDER BY minute) AS gap FROM {source}),
  numbered AS (SELECT *, sum(CASE WHEN gap<={EPISODE_GAP_MINUTES} THEN 0 ELSE 1 END) OVER (ORDER BY minute) AS episode FROM gaps)
SELECT min(minute)*60*{S} AS from_us, max(minute)*60*{S} AS to_us, count(*) AS minutes, round(max(v), 1) AS worst FROM numbered GROUP BY episode ORDER BY episode"""


_CPU = f"""WITH cores AS (SELECT s.at_us, s.process_cpu_pct, coalesce(l.cpu_count, getvariable('cores')) AS cores
    FROM snapshots s ASOF LEFT JOIN (SELECT started_at_us, cpu_count FROM lives) l ON l.started_at_us<=s.at_us WHERE process_cpu_pct IS NOT NULL),
  by_minute AS (SELECT at_us//60000000 AS minute, avg(process_cpu_pct*cores) AS pct FROM cores GROUP BY 1),
  smooth AS (SELECT minute, avg(pct) OVER (ORDER BY minute RANGE BETWEEN 4 PRECEDING AND CURRENT ROW) AS v FROM by_minute),
  fired AS (SELECT * FROM smooth WHERE v>={CPU_CORE_PCT}),
  {_episodes('fired')}"""

# is_open: in the last record of open works of the life that runs, and not closed since. That record is written only while
# some work is old, so being in it is not enough.
_AGE = f"""WITH seen AS (SELECT * FROM now_open_works WHERE at_us>=getvariable('from_us') AND at_us<getvariable('until_us')),
  newest AS (SELECT max(at_us) AS at_us FROM seen WHERE at_us>=coalesce((SELECT max(started_at_us) FROM lives), 0)),
  closed AS (SELECT work_id FROM events WHERE NOT is_partial AND work_id IN (SELECT work_id FROM seen)),
  aged AS (SELECT s.work_id, any_value(s.owner) AS owner_key, min(s.at_us) AS fired_at_us, max(age_ms) AS age_ms, bool_or(waiting_on_work_id IS NOT NULL) AS has_waited,
      coalesce(max(s.at_us)=any_value(newest.at_us), false) AND s.work_id NOT IN (SELECT work_id FROM closed) AS is_open
    FROM seen s, newest WHERE age_ms>={AGE_MS} GROUP BY 1)
SELECT owner_key, count(*) AS works, count(*) FILTER (is_open) AS still_open, count(*) FILTER (has_waited) AS waited_for_another, round(max(age_ms)/1000, 1) AS oldest_s,
  min(fired_at_us) AS first_fired_us, max(fired_at_us) AS last_fired_us FROM aged GROUP BY 1 ORDER BY still_open DESC, oldest_s DESC, owner_key"""

_AGE_HINDSIGHT = f"""WITH long AS (SELECT ceil(t0+{AGE_MS // 1000}) AS s0, ceil(ts)-1 AS s1, t0 FROM requests WHERE ms>={AGE_MS}),
  span AS (SELECT unnest(range(CAST(floor(s0/60) AS BIGINT), CAST(floor(s1/60) AS BIGINT)+1)) AS minute, s1, t0 FROM long WHERE s1>=s0),
  fired AS (SELECT minute, max(least(s1, minute*60+59)-t0) AS v FROM span WHERE minute IN (SELECT minute FROM logged) GROUP BY 1),
  {_episodes('fired')}"""

_TRACK = "STRUCT(began BIGINT, calls BIGINT, p DOUBLE, base DOUBLE, base_lives BIGINT[], alarm BOOLEAN, open BOOLEAN, harmed BOOLEAN)[]"
_EMPTY = f"'base': NULL::DOUBLE, 'open': false, 'level': NULL::DOUBLE, 'good': []::DOUBLE[], 'good_lives': []::BIGINT[], 'track': []::{_TRACK}"
#: Each route's lives in order, and what every life was judged against. The state is carried in the element: ``good``
#: are the prices of the last healthy lives. A harmed life, one under an open jump or over the budget never enters them.
#: A life with fewer calls changes nothing. An accepted life closes the jump, and its price is the only one of the base:
#: it is the first with enough calls from the entry's moment on, so a short life right after the change does not lose the entry.
_PRICE_TRACK = f"""priced AS (SELECT owner_key, started_at_us, calls, p50_ms AS p, harm_minutes>0 AS harmed FROM prices WHERE record_kind='request' AND calls>={JUMP_MIN_CALLS}),
  accepted AS (SELECT owner_key, min(started_at_us) AS first_us FROM optimizer_journal JOIN priced ON owner_key=candidate AND started_at_us>=applied_start_us
    WHERE accepted_as_normal GROUP BY owner_key, entry_id),
  steps AS (SELECT *, (owner_key, started_at_us) IN (SELECT (owner_key, first_us) FROM accepted) AS accepted FROM priced),
  lists AS (SELECT owner_key, list({{'began': started_at_us, 'calls': calls, 'p': p, 'harmed': harmed, 'accepted': accepted, {_EMPTY}}} ORDER BY started_at_us) AS steps
    FROM steps GROUP BY owner_key HAVING max(p)>={JUMP_RATIO}*min(p) AND max(p)-min(p)>={JUMP_MIN_MS}),     -- no other route can have jumped
  walked AS (SELECT owner_key, list_reduce(list_prepend({{'began': 0::BIGINT, 'calls': 0::BIGINT, 'p': 0::DOUBLE, 'harmed': false, 'accepted': false, {_EMPTY}}}, steps), (s, x) ->
    list_transform([list_median(s.good)], b ->
      list_transform([NOT x.accepted AND coalesce(x.p>={JUMP_RATIO}*CASE WHEN s.open THEN s.level ELSE b END AND x.p-b>={JUMP_MIN_MS}, false)], alarm ->
        list_transform([NOT x.accepted AND (alarm OR (s.open AND x.p>={JUMP_CLOSE_RATIO}*b))], now ->
          list_transform([NOT (x.harmed OR now OR (b IS NULL AND x.p>={BUDGET_P50_MS}))], healthy ->
            {{'began': x.began, 'calls': x.calls, 'p': x.p, 'harmed': x.harmed, 'accepted': x.accepted, 'base': b, 'open': now, 'level': CASE WHEN alarm THEN x.p ELSE s.level END,
             'good': CASE WHEN x.accepted THEN [x.p] WHEN healthy THEN list_append(s.good, x.p)[-{HEALTHY_LIVES}:] ELSE s.good END,
             'good_lives': CASE WHEN x.accepted THEN [x.began] WHEN healthy THEN list_append(s.good_lives, x.began)[-{HEALTHY_LIVES}:] ELSE s.good_lives END,
             'track': list_append(s.track, {{'began': x.began, 'calls': x.calls, 'p': x.p, 'base': b, 'base_lives': s.good_lives, 'alarm': alarm, 'open': now, 'harmed': x.harmed}})}}
          )[1])[1])[1])[1]).track AS track FROM lists),
  track AS (SELECT owner_key, t.* FROM (SELECT owner_key, unnest(track) AS t FROM walked)),
  -- A jump goes on until the price is back, the operator accepts it, or a further jump takes over.
  jumps AS (SELECT * FROM (SELECT *, lead(began) OVER (PARTITION BY owner_key ORDER BY began) AS ended, lead(alarm) OVER (PARTITION BY owner_key ORDER BY began) AS goes_on
    FROM track WHERE alarm OR NOT open) WHERE alarm)"""

_JUMPS = f"""WITH {_PRICE_TRACK}
SELECT owner_key, began AS started_at_us, calls, round(p, 1) AS p50_ms, round(base, 1) AS base_ms, round(p/base, 2) AS ratio, harmed AS is_harmed, ended AS ended_at_us,
  CASE WHEN ended IS NULL THEN 'open' WHEN goes_on THEN 'jumped again' ELSE 'closed' END AS state
FROM jumps WHERE coalesce(ended, getvariable('until_us'))>getvariable('from_us') ORDER BY began, owner_key"""

_ROUTE_BUDGET = f"""WITH p AS (SELECT * FROM prices WHERE record_kind='request' AND calls>={BUDGET_MIN_CALLS}),
  healthy AS (SELECT owner_key, min(started_at_us) AS since FROM p WHERE calls>={JUMP_MIN_CALLS} AND harm_minutes=0 AND p50_ms<{BUDGET_P50_MS} GROUP BY 1)
SELECT owner_key, min(started_at_us) AS first_start_us, count(*) AS lives, CAST(sum(calls) AS BIGINT) AS calls, round(max(p50_ms)) AS worst_p50_ms
FROM p LEFT JOIN healthy USING (owner_key) JOIN lives_in_period USING (server_pid, started_at_us)
WHERE p50_ms>={BUDGET_P50_MS} AND started_at_us<=coalesce(since, started_at_us) GROUP BY owner_key ORDER BY 2, 1"""

_START_BUDGET = f"""WITH w AS (SELECT record_kind, ms, is_partial, ended_at_us FROM works
    WHERE (work_kind='start' AND NOT is_partial) OR (record_kind='request' AND NOT is_partial AND owner_key IN {quoted(TERMINAL_ROUTES)})),
  s AS (SELECT l.server_pid, l.started_at_us, quantile_disc(ms, 0.95) FILTER (record_kind='request' AND w.ended_at_us>=l.started_at_us+{120 * S} AND w.ended_at_us<l.started_at_us+{SETTLE_S * S}) AS p95_ms,
      count(*) FILTER (record_kind='request' AND w.ended_at_us>=l.started_at_us+{120 * S} AND w.ended_at_us<l.started_at_us+{SETTLE_S * S}) AS requests,
      max(w.ended_at_us-l.started_at_us) FILTER (record_kind<>'request')/{S} AS last_job_s
    FROM lives l JOIN w ON w.ended_at_us>=l.started_at_us AND w.ended_at_us<least(l.ended_at_us, l.started_at_us+{START_WATCH_S * S})
    WHERE l.started_at_us>=getvariable('from_us') GROUP BY ALL)
SELECT started_at_us, round(p95_ms) AS terminal_p95_ms, requests, round(last_job_s, 1) AS last_job_s,
  coalesce(requests>={START_MIN_REQUESTS} AND p95_ms>{START_P95_MS}, false) AS is_over_latency, coalesce(last_job_s>{START_JOB_S}, false) AS is_over_jobs
FROM s WHERE is_over_latency OR is_over_jobs ORDER BY started_at_us"""

GUARDS = (
    Mart("cpu_guard", f"the server's processor, mean of five minutes, at {CPU_CORE_PCT} % of one core or more", _CPU),
    Mart("age_guard", f"works that stayed open {AGE_MS // 1000} s or longer, from the records of open works", _AGE),
    Mart("price_jumps", f"a route's median in a life is {JUMP_RATIO} times that of its last {HEALTHY_LIVES} healthy lives, and {JUMP_MIN_MS} ms more; open until it is "
         f"under {JUMP_CLOSE_RATIO} times the base or accepted as normal in the journal", _JUMPS),
    Mart("route_budget", f"a route without a healthy life to compare with: a median of {BUDGET_P50_MS} ms or more", _ROUTE_BUDGET),
    Mart("start_budget", f"a start after which the terminal routes' p95 of minutes 2-10 is above {START_P95_MS} ms, or the last start job ends after {START_JOB_S} s", _START_BUDGET),
)

# ---------------------------------------------------------------- where the time of a work goes

_PARTS = ("cpu_ms", "runq_ms", "lock_wait_ms", "file_wait_ms", "notify_wait_ms", "child_wait_ms", "pool_queue_ms")
_NAMED = "+".join(f"coalesce({c}, 0)" for c in _PARTS)


def _share(x: str) -> str:
    return f"round(100*sum({x})/sum(ms), 1)"


def _at_most(limit: str, x: str) -> str:
    """The smaller of the two, and nothing where ``x`` is not known: ``least`` alone would answer the limit."""
    return f"CASE WHEN {x} IS NOT NULL THEN least({limit}, {x}) END"


# How long a request's jobs waited for a thread and what they used are in their own records. Old requests hold it themselves.
_JOBS = """jobs AS (SELECT root_work_id AS work_id, sum(pool_queue_ms) AS queue_ms, sum(cpu_ms) AS job_cpu_ms FROM events WHERE work_kind='pool' GROUP BY 1)"""

# The works inside a work, as one stretch where they overlap and only while it ran: what it waited for them, a pool's job
# or a stage. A job's ms begin when it is handed over: its wait for a thread is left out where the request itself has that
# as pool_queue_ms, or it would count twice. No more than the measured parts leave, so that tasks beside each other do not make more than the whole.
_DECOMPOSITION = f"""WITH {_JOBS},
  slow AS (SELECT works.* REPLACE (CASE WHEN record_kind='request' THEN coalesce(pool_queue_ms, {_at_most('ms-cpu_ms', 'queue_ms')}) ELSE pool_queue_ms END AS pool_queue_ms)
    FROM works LEFT JOIN jobs USING (work_id) WHERE cpu_scope='work' AND ms>={SLOW_MS}),
  spans AS (SELECT w.work_id, greatest(c.ended_at_us-greatest(0, c.ms-CASE WHEN w.record_kind='request' AND w.pool_queue_ms IS NOT NULL THEN coalesce(c.pool_queue_ms, 0) ELSE 0 END)*1000, w.ended_at_us-w.ms*1000) AS a, least(c.ended_at_us, w.ended_at_us) AS z
    FROM all_works c JOIN slow w ON c.parent_work_id=w.work_id WHERE c.ms IS NOT NULL AND NOT coalesce(c.is_after_parent, false)),
  apart AS (SELECT work_id, z-greatest(a, coalesce(max(z) OVER (PARTITION BY work_id ORDER BY a, z ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), a)) AS us FROM spans),
  held AS (SELECT work_id, sum(us)/1000 AS ms FROM apart WHERE us>0 GROUP BY work_id),
  parts AS (SELECT s.*, least(coalesce(held.ms, 0), greatest(0, s.ms-({_NAMED}))) AS inner_work_ms FROM slow s LEFT JOIN held USING (work_id))
SELECT owner_key, count(*) AS works, round(sum(ms)/1000, 1) AS wall_s, {', '.join(f"{_share(c)} AS {c.removesuffix('_ms')}_pct" for c in (*_PARTS, 'inner_work_ms'))},
  {_share(f'ms-({_NAMED})-inner_work_ms')} AS unnamed_pct FROM parts GROUP BY owner_key ORDER BY wall_s DESC, owner_key"""

# Requests of the old recorder name only locks, the pool's queue and the last pool job; their children are linked by the trace.
_DECOMPOSITION_OLD = f"""WITH {_JOBS},
  c AS (SELECT work_id, sum(ms) AS ms FROM children WHERE NOT is_from_hook GROUP BY 1),
  e AS (SELECT work_id, sum(wait_ms) AS ms FROM now_wait_edges WHERE ended_at_us<getvariable('until_us') GROUP BY 1),
  r AS (SELECT w.ms, coalesce(cpu_ms, {_at_most('w.ms', 'job_cpu_ms')}, 0) AS cpu, least(w.ms, coalesce(e.ms, 0)) AS lock, least(w.ms, coalesce(c.ms, 0)) AS child,
      coalesce(pool_queue_ms, {_at_most('w.ms', 'queue_ms')}, 0) AS pool, least(w.ms, cpu+lock+child+pool) AS named
    FROM requests w LEFT JOIN jobs USING (work_id) LEFT JOIN c USING (work_id) LEFT JOIN e USING (work_id) WHERE w.ms>={SLOW_MS} AND cpu_scope IS DISTINCT FROM 'work')
SELECT count(*) AS slow_requests, round(sum(ms)/6e4, 1) AS wall_min, {', '.join(f'{_share(x)} AS {x}_pct' for x in ('cpu', 'lock', 'child', 'pool'))},
  {_share('ms-named')} AS unnamed_pct FROM r HAVING count(*)>0"""

# An interval waited for H belongs to whom H itself waited for in it; the rest is H's own. A holder nobody knows ends the
# chain under the name of what was waited for, so that H does not answer for it.
_WALK = f"""WITH RECURSIVE edges AS (SELECT work_id AS w, coalesce(holder_work_id, hash(coalesce(holder_owner, resource, wait_kind))) AS h,
      coalesce(holder_owner, CASE WHEN holder_pid IS NULL THEN 'unknown holder: ' ELSE 'another process: ' END || coalesce(resource, wait_kind)) AS o,
      wait_started_us AS a, wait_started_us+CAST(wait_ms*1000 AS BIGINT) AS z FROM now_wait_edges
    WHERE wait_ms>={EDGE_MIN_MS} AND wait_started_us IS NOT NULL AND ended_at_us>=getvariable('from_us') AND ended_at_us<getvariable('until_us')),
  walk AS (SELECT w, h, o, a, z, 1 AS depth FROM edges UNION ALL
    SELECT walk.w, e.h, e.o, greatest(walk.a, e.a), least(walk.z, e.z), depth+1 FROM walk JOIN edges e ON e.w=walk.h AND e.a<walk.z AND e.z>walk.a
    WHERE depth<{CHAIN_DEPTH_MAX} AND e.h<>walk.w),
  passed AS (SELECT walk.h, walk.o, sum(least(walk.z, e.z)-greatest(walk.a, e.a))/1000 AS ms FROM walk JOIN edges e ON e.w=walk.h AND e.a<walk.z AND e.z>walk.a GROUP BY ALL)"""

_ROOTS = f"""{_WALK},
  incoming AS (SELECT h, any_value(o) AS owner_key, count(DISTINCT w) AS victims, sum(z-a)/1000 AS ms FROM walk GROUP BY h)
SELECT owner_key, victims, round(i.ms, 1) AS incoming_ms, round(coalesce(p.ms, 0), 1) AS passed_on_ms, round(greatest(0, i.ms-coalesce(p.ms, 0)), 1) AS own_ms,
  CASE WHEN coalesce(p.ms, 0)<={ROOT_PASSES_AT_MOST}*i.ms THEN 'root' ELSE 'victim' END AS verdict
FROM incoming i LEFT JOIN (SELECT h, sum(ms) AS ms FROM passed GROUP BY h) p USING (h) ORDER BY own_ms DESC, owner_key LIMIT 20"""

_BLOCKERS = f"""{_WALK},
  own AS (SELECT i.o AS owner_key, greatest(0, i.ms-coalesce(p.ms, 0)) AS ms FROM (SELECT o, sum(z-a)/1000 AS ms FROM walk GROUP BY o) i
    LEFT JOIN (SELECT o, sum(ms) AS ms FROM passed GROUP BY o) p USING (o)),
  total AS (SELECT sum(ms) AS ms FROM works),
  cost AS (SELECT owner, sum(cpu_ms)/1000 AS cpu_s, sum(write_physical_bytes-coalesce(write_cancelled_bytes, 0))/1e9 AS disk_gb, sum(minor_faults_count)*{PAGE_BYTES}/1e9 AS paged_gb FROM works GROUP BY 1)
SELECT owner_key, round(own.ms/1000, 1) AS caused_wait_s, round(100*own.ms/nullif(total.ms, 0), 2) AS ceiling_pct, round(cpu_s, 1) AS own_cpu_s, round(disk_gb, 2) AS disk_gb,
  round(paged_gb, 2) AS page_turnover_gb FROM own LEFT JOIN cost ON cost.owner=owner_key, total ORDER BY own.ms DESC, owner_key LIMIT 20"""

# ---------------------------------------------------------------- growth with the data


def _law(points: str) -> str:
    """ln c = ln a + b ln n by least squares over (owner_key, n, c); ``n_at_limit`` is where c reaches the limit."""
    return f"""p AS (SELECT owner_key, ln(n) AS x, ln(c) AS y, n FROM ({points}) WHERE n>0 AND c>0),
  f AS (SELECT owner_key, count(*) AS k, regr_slope(y, x) AS b, regr_intercept(y, x) AS la, regr_sxx(y, x) AS sxx, regr_syy(y, x) AS syy, max(n)/min(n) AS span
    FROM p GROUP BY owner_key HAVING count(*)>={SCALE_MIN_POINTS} AND min(n)<max(n)),
  s AS (SELECT *, sqrt(greatest(0, syy-b*b*sxx)/(k-2)/sxx) AS se,       -- standard error of the slope
    1.96+2.4/(k-2)+3.0/((k-2)*(k-2)) AS t FROM f)                       -- close to Student's 97.5 % point from 8 points up
SELECT owner_key, k AS points, round(span, 2) AS volume_span, round(b, 3) AS b, round(b-t*se, 3) AS b_low, round(b+t*se, 3) AS b_high,
  CASE WHEN span<{SCALE_MIN_SPAN} THEN 'volume span too small' WHEN b-t*se<=0 THEN 'no growth proven' ELSE 'grows' END AS verdict,
  CASE WHEN span>={SCALE_MIN_SPAN} AND b-t*se>0 THEN round(exp((ln({SCALE_LIMIT_MS})-la)/b)) END AS n_at_limit FROM s ORDER BY verdict='grows' DESC, b_low DESC, owner_key"""


_SCALING = f"""WITH {_law('''SELECT owner_key, s.chats_count AS n, cpu_ms AS c FROM (SELECT * FROM works WHERE cpu_scope='work' AND NOT is_partial) w
    ASOF JOIN (SELECT server_pid, at_us, chats_count FROM now_server_snapshots WHERE chats_count IS NOT NULL) s ON s.server_pid=w.server_pid AND s.at_us<=w.ended_at_us''')}"""

_SCALING_LIVES = f"""WITH volume AS (SELECT l.server_pid, l.started_at_us, median(known_agents) AS n FROM lives_in_period l
    JOIN requests r ON r.ended_at_us>=l.started_at_us AND r.ended_at_us<l.ended_at_us WHERE known_agents>0 GROUP BY ALL),
  {_law(f"SELECT owner_key, n, p50_ms AS c FROM prices JOIN volume USING (server_pid, started_at_us) WHERE record_kind='request' AND calls>={JUMP_MIN_CALLS}")}"""

# ---------------------------------------------------------------- work nobody needed

_REREADS = """WITH read AS (SELECT owner, sum(read_logical_bytes-read_physical_bytes)/1e9 AS cached_gb FROM works GROUP BY 1)
SELECT work_owner AS owner_key, file, CAST(sum(opens_count) AS BIGINT) AS opens, CAST(sum(unchanged_opens_count) AS BIGINT) AS unchanged_opens,
  round(100*sum(unchanged_opens_count)/nullif(sum(opens_count), 0), 1) AS unchanged_pct, round(sum(unchanged_bytes)/1e9, 3) AS unchanged_gb, round(any_value(cached_gb), 2) AS owner_cached_gb
FROM now_file_rereads LEFT JOIN read ON owner=work_owner WHERE at_us>=getvariable('from_us') AND at_us<getvariable('until_us')
GROUP BY 1, 2 ORDER BY sum(unchanged_bytes) DESC, 1, 2 LIMIT 30"""

_QUIET = "quiet AS (SELECT minute FROM logged EXCEPT SELECT minute FROM changes WHERE is_record_change)"
_QUIET_POLLING = f"""WITH {_QUIET}
SELECT coalesce(owner_key, 'all of them') AS owner_key, count(*) AS polls, count(q.minute) AS polls_quiet, round(100*count(q.minute)/count(*), 1) AS quiet_pct,
  round(sum(ms)/3.6e6, 2) AS wall_h, round(coalesce(sum(ms) FILTER (q.minute IS NOT NULL), 0)/3.6e6, 2) AS wall_quiet_h
FROM requests LEFT JOIN quiet q ON q.minute=ended_at_us//60000000 WHERE owner_key IN {quoted(POLLED_ROUTES)}
GROUP BY ROLLUP(owner_key) HAVING count(*)>0 ORDER BY wall_quiet_h DESC, owner_key"""

_DAY = "CAST(DATE '1970-01-01'+CAST((minute*60+getvariable('offset_s'))//86400 AS INTEGER) AS VARCHAR)"
_CATALOGUE = f"""WITH v AS (SELECT {_DAY} AS day, count(*) AS versions, median(gap) AS gap_s FROM (
      SELECT ended_at_us//60000000 AS minute, (ended_at_us-lag(ended_at_us) OVER (PARTITION BY server_pid ORDER BY ended_at_us))/{S} AS gap
      FROM works WHERE owner_key='catalogue:write') GROUP BY 1),
  f AS (SELECT {_DAY} AS day, count(*) FILTER (mask='IN_MODIFY' AND name LIKE '%.parquet') AS writes, count(*) AS events,
      count(DISTINCT catalogue_version) FILTER (name='manifest.json') AS seen FROM changes WHERE area='catalogue' GROUP BY 1),
  h AS (SELECT {_DAY} AS day, count(*)/60 AS hours FROM logged GROUP BY 1)
SELECT day, round(hours, 1) AS logged_h, coalesce(versions, 0) AS versions, coalesce(seen, 0) AS versions_seen_by_watcher, round(24*coalesce(versions, 0)/hours, 1) AS versions_per_24h,
  round(gap_s) AS median_gap_s, coalesce(writes, 0) AS parquet_write_events, coalesce(events, 0) AS watcher_events FROM h LEFT JOIN v USING (day) LEFT JOIN f USING (day) ORDER BY day"""

_WRITES = """SELECT owner_key, round(sum(write_logical_bytes)/1e9, 3) AS logical_gb, round(sum(write_physical_bytes)/1e9, 3) AS disk_gb, round(sum(write_cancelled_bytes)/1e9, 3) AS cancelled_gb,
  round(sum(write_physical_bytes-coalesce(write_cancelled_bytes, 0))/sum(write_logical_bytes), 2) AS disk_per_logical
FROM works GROUP BY owner_key HAVING sum(write_logical_bytes)>0 ORDER BY sum(write_physical_bytes) DESC NULLS LAST, owner_key LIMIT 20"""

_BURST_GROUPS = f"""bursts AS (SELECT work_id, executable, coalesce(operation, '') AS operation, count(*) AS n, sum(ms)-max(ms) AS beyond_ms FROM children
    WHERE work_id IS NOT NULL AND NOT is_from_hook GROUP BY work_id, executable, coalesce(operation, ''), target_key HAVING count(*)>={BURST_MIN})"""
_BURSTS = f"""WITH {_BURST_GROUPS}
SELECT coalesce(w.owner_key, '(no record of the work)') AS owner_key, executable, b.operation, count(*) AS bursts, CAST(sum(n) AS BIGINT) AS children, max(n) AS largest,
  round(sum(beyond_ms)/6e4, 1) AS beyond_one_min FROM bursts b LEFT JOIN all_works w USING (work_id) GROUP BY 1, 2, 3 ORDER BY beyond_one_min DESC, children DESC, 1, 2, 3 LIMIT 20"""

# ---------------------------------------------------------------- memory

_RSS = f"""m AS (SELECT l.server_pid, l.started_at_us, at_us//60000000 AS minute, avg(rss_bytes)/1048576 AS mb FROM lives l
    JOIN snapshots s ON s.at_us>=l.started_at_us+{SETTLE_S * S} AND s.at_us<l.ended_at_us WHERE rss_bytes IS NOT NULL AND (source='monitor' OR s.record_kind='snapshot') GROUP BY ALL)"""
_MEMORY = f"""WITH {_RSS},
  f AS (SELECT started_at_us, count(*) AS k, regr_slope(mb, minute/60) AS b, regr_sxx(mb, minute/60) AS sxx, regr_syy(mb, minute/60) AS syy, arg_max(mb, minute) AS last_mb, max(mb) AS top_mb
    FROM m GROUP BY ALL HAVING count(*)>=120)
SELECT started_at_us, round(k/60, 1) AS hours, round(b, 1) AS mb_per_h, round(1.96*sqrt(greatest(0, syy-b*b*sxx)/(k-2)/sxx), 1) AS plus_minus, round(b*b*sxx/nullif(syy, 0), 2) AS r2,
  round(last_mb) AS last_mb, round(top_mb) AS top_mb FROM f ORDER BY b DESC, started_at_us"""

_CENSUS = f"""WITH {_RSS},
  s AS (SELECT *, regr_slope(mb, minute/60) OVER w AS b, regr_r2(mb, minute/60) OVER w AS r2, count(*) OVER w AS k FROM m
    WINDOW w AS (PARTITION BY server_pid, started_at_us ORDER BY minute RANGE BETWEEN {CENSUS_WINDOW_MINUTES - 1} PRECEDING AND CURRENT ROW)),
  fired AS (SELECT *, 'slope' AS rule FROM s WHERE k>={CENSUS_MIN_MINUTES} AND b>={CENSUS_MB_PER_H} AND r2>={CENSUS_R2} UNION ALL SELECT *, 'ceiling' FROM s WHERE mb>={CENSUS_CEILING_MB})
SELECT started_at_us, rule, min(minute)*60*{S} AS fired_at_us, round(arg_min(mb, minute)) AS rss_mb, round(arg_min(b, minute)) AS mb_per_h, round(arg_min(r2, minute), 2) AS r2
FROM fired GROUP BY started_at_us, rule ORDER BY fired_at_us, rule"""

# ---------------------------------------------------------------- what the screen waits for

# A second is waited when a request of a screen route is open in it.
_SECONDS = f"""seconds AS (SELECT owner_key, ts, unnest(range(CAST(ceil(t0) AS BIGINT), CAST(ceil(ts) AS BIGINT))) AS sec FROM requests WHERE owner_key IN {quoted(SCREEN_ROUTES)}),
  waited AS (SELECT sec, count(DISTINCT owner_key) AS routes, any_value(owner_key) AS one FROM seconds GROUP BY sec)"""
_SCREEN_WAIT = f"""WITH {_SECONDS}, total AS (SELECT count(*) AS s FROM waited)
SELECT o.owner_key, round(open_s/3600, 2) AS open_h, round(coalesce(alone_s, 0)/3600, 2) AS alone_h, round(100*coalesce(alone_s, 0)/total.s, 1) AS ceiling_pct,
  CASE WHEN coalesce(alone_s, 0)<total.s THEN round(1/(1-coalesce(alone_s, 0)/total.s), 2) END AS speedup_at_most, round(total.s/3600, 2) AS all_waited_h
FROM (SELECT owner_key, count(DISTINCT sec) AS open_s FROM seconds GROUP BY 1) o LEFT JOIN (SELECT one AS owner_key, count(*) AS alone_s FROM waited WHERE routes=1 GROUP BY 1) USING (owner_key), total
ORDER BY coalesce(alone_s, 0) DESC, owner_key"""

_STACKS = """WITH s AS (SELECT owner, stack_id, count(*) AS windows, sum(weight_ms) AS ms FROM now_cpu_stacks WHERE owner IS NOT NULL
    AND at_us>=getvariable('from_us') AND at_us<getvariable('until_us') GROUP BY 1, 2),
  ranked AS (SELECT *, sum(ms) OVER (PARTITION BY owner) AS owner_ms, row_number() OVER (PARTITION BY owner ORDER BY ms DESC, stack_id) AS place FROM s)
SELECT owner AS owner_key, round(owner_ms/1000, 1) AS owner_s, round(ms/1000, 1) AS stack_s, windows, frames[-1] AS innermost, array_to_string(frames, ' > ') AS stack
FROM ranked JOIN now_stack_texts USING (stack_id) WHERE place<=3 ORDER BY owner_ms DESC, owner, place LIMIT 30"""

_M_US = 60 * S


def _client_server(minutes_cte: str) -> str:
    return f"""bounds AS (SELECT min(minute) AS first_m, max(minute) AS last_m FROM {minutes_cte}),
  srv AS (SELECT minute, quantile_disc(ms, 0.95) AS p95_ms, max(ms) AS max_ms FROM (
      SELECT unnest(range(greatest(began_us//{_M_US}, first_m), least(greatest(began_us, ended_at_us-1)//{_M_US}, last_m)+1)) AS minute, ms
      FROM (SELECT ended_at_us, ms, greatest(0, ended_at_us-CAST(round(least(greatest(ms, 0), 3.25e13)*1000) AS BIGINT)) AS began_us FROM requests), bounds
      WHERE first_m IS NOT NULL AND ended_at_us>=first_m*{_M_US} AND began_us<(last_m+1)*{_M_US})
    WHERE minute IN (SELECT minute FROM {minutes_cte}) GROUP BY 1),
  api AS (SELECT minute_us//{_M_US} AS minute, max(max_ms) AS max_ms, sum(coalesce(failed_count, 0)) AS failed_count
    FROM now_client_api WHERE minute_us>=getvariable('from_us') AND minute_us<getvariable('until_us') GROUP BY 1)"""


_CLIENT_STALLED = f"(coalesce(frames_over_200_count, 0)>=1 OR coalesce(longtask_max_ms, 0)>={CLIENT_STALL_MS} OR coalesce(longtask_ms, 0)>={CLIENT_LONGTASK_MIN_MS})"
_CLIENT_STALL_MS_EXPR = (f"greatest(coalesce(longtask_ms, 0), coalesce(frames_over_200_count, 0)*{CLIENT_STALL_MS}, "
                         f"CASE WHEN coalesce(frames_over_200_count, 0)>=1 THEN coalesce(frame_max_ms, 0) ELSE 0 END)")
_SERVER_FAST = (f"coalesce(srv.max_ms<{SERVER_FAST_MAX_MS} AND srv.p95_ms<{SERVER_FAST_P95_MS} "
                f"AND coalesce(api.failed_count, 0)=0 AND coalesce(api.max_ms, 0)<{SERVER_FAST_MAX_MS}, false)")
_CLIENT_STALLS = f"""WITH {_client_server('client_pages')},
  joined AS (SELECT p.*, {_SERVER_FAST} AS server_fast, {_CLIENT_STALLED} AS stalled, {_CLIENT_STALL_MS_EXPR} AS stall_ms
    FROM client_pages p LEFT JOIN srv USING (minute) LEFT JOIN api USING (minute))
SELECT route, count(*) AS active_minutes, count(*) FILTER (stalled) AS stall_minutes, count(*) FILTER (stalled AND server_fast) AS fast_server_stall_minutes,
  CAST(sum(frames_over_200_count) FILTER (stalled AND server_fast) AS BIGINT) AS frames_over_200,
  round(max(frame_max_ms) FILTER (stalled AND server_fast), 1) AS worst_frame_ms, round(max(longtask_max_ms) FILTER (stalled AND server_fast), 1) AS worst_longtask_ms,
  round(coalesce(sum(longtask_ms) FILTER (stalled AND server_fast), 0)/1000, 1) AS fast_server_longtask_s,
  round(coalesce(sum(stall_ms) FILTER (stalled AND server_fast), 0)/1000, 1) AS fast_server_stall_s
FROM joined GROUP BY route HAVING count(*) FILTER (stalled)>0 ORDER BY fast_server_stall_s DESC, stall_minutes DESC, route"""

MARTS = GUARDS + (
    Mart("age_guard_hindsight", "minutes with a request open for as long, found from its length once it had ended: for records without open works", _AGE_HINDSIGHT),
    Mart("decomposition", f"works of {SLOW_MS} ms or more by owner: the share of each measured part and of the works inside it; unnamed is the rest, the interpreter's lock and uncounted reads", _DECOMPOSITION),
    Mart("decomposition_old_records", "the same for requests whose processor was not measured", _DECOMPOSITION_OLD),
    Mart("root_blockers", "works others waited for: a wait inside which the holder itself waited is passed on to whom it waited for; a root passes on a fifth at most", _ROOTS),
    Mart("blockers_ranked", "by owner: the wait it caused itself, as a share of the time of all works; its processor, disk and page turnover beside it", _BLOCKERS),
    Mart("scaling", "the exponent of the processor time against the number of chats, with a 95 % interval", _SCALING),
    Mart("scaling_by_life", "the same with one point a life: a route's median time against the known agents", _SCALING_LIVES),
    Mart("rereads", "files opened again unchanged, by owner", _REREADS),
    Mart("quiet_polling", "requests of the polled routes that ended in a minute without one change of a record", _QUIET_POLLING),
    Mart("catalogue_by_day", "versions of the catalogue written, by local day", _CATALOGUE),
    Mart("write_amplification", "written by the program, by the disk, and cancelled before the disk, by owner", _WRITES),
    Mart("child_bursts", f"{BURST_MIN} or more equal child programs in one work: the time of all but the longest", _BURSTS),
    Mart("memory_slopes", "resident memory against hours in lives with two hours of data after their first ten minutes", _MEMORY),
    Mart("census_fires", f"the first minute of a life when memory grows {CENSUS_MB_PER_H} MB an hour over {CENSUS_WINDOW_MINUTES} minutes, or reaches {CENSUS_CEILING_MB} MB", _CENSUS),
    Mart("screen_wait", "seconds a screen route was open, and open alone: that much waiting goes if it takes no time", _SCREEN_WAIT),
    Mart("stacks", "the heaviest stacks of the owners with the most sampled time", _STACKS),
    Mart("client_stalls", f"pages whose frames or long tasks reached {CLIENT_STALL_MS} ms (or {CLIENT_LONGTASK_MIN_MS} ms of long tasks in a minute) while the server answered quickly",
         _CLIENT_STALLS),
)

# ---------------------------------------------------------------- the issue

_DAYS = "(SELECT count(*)/1440 FROM logged)"
# For a query that asks for the minutes twice: without it DuckDB keeps all the works they are made from, to read them twice.
_LOGGED_ONCE = "logged AS MATERIALIZED (SELECT * FROM temp.logged)"


def excess_sql(spans: str) -> str:
    """For each span (owner_key, state, since, until, base_lives): the time of the route's calls above its mean in the base
    lives, and the same share of the seconds when nothing else on the screen was open."""
    return f"""WITH {_SECONDS}, spans AS ({spans}),
  base AS (SELECT s.owner_key, s.since, avg(r.ms) AS ms FROM (SELECT owner_key, since, unnest(base_lives) AS life FROM spans) s JOIN lives l ON l.started_at_us=s.life
    JOIN all_works r ON r.record_kind='request' AND r.owner_key=s.owner_key AND r.ended_at_us>=l.started_at_us+{SETTLE_S * S} AND r.ended_at_us<l.ended_at_us GROUP BY ALL),
  spent AS (SELECT s.owner_key, s.since, sum(r.ms) AS ms, count(*) AS n FROM spans s JOIN requests r ON r.owner_key=s.owner_key AND r.ended_at_us>=s.since AND r.ended_at_us<s.until GROUP BY ALL),
  alone AS (SELECT s.owner_key, s.since, count(*)/3600 AS h FROM spans s JOIN waited w ON routes=1 AND one=s.owner_key AND sec*{S}>=s.since AND sec*{S}<s.until GROUP BY ALL),
  days AS (SELECT s.owner_key, s.since, count(*)/1440 AS n FROM spans s JOIN logged ON minute*60*{S}>=s.since AND minute*60*{S}<s.until GROUP BY ALL)
SELECT s.owner_key AS candidate, s.state, s.since AS since_us, (spent.ms-spent.n*base.ms)/3.6e6 AS number, coalesce(alone.h, 0)*(1-spent.n*base.ms/nullif(spent.ms, 0)) AS critical_h, days.n AS days
FROM spans s JOIN base USING (owner_key, since) JOIN spent USING (owner_key, since) JOIN days USING (owner_key, since) LEFT JOIN alone USING (owner_key, since)"""


def beside_sql(owners: str) -> str:
    """For each route of ``owners`` (owner_key, state): how much longer the screen's requests took when they began while it ran, against the
    others of the same lives; critical: the waited seconds beside it above the usual share."""
    return f"""WITH {_SECONDS}, owners AS ({owners}),
  ran AS (SELECT DISTINCT o.owner_key AS o, started_at_us AS life, unnest(range(CAST(floor(t0) AS BIGINT), CAST(floor(ts) AS BIGINT)+1)) AS sec
    FROM owners o JOIN requests r USING (owner_key) JOIN lives l ON r.ended_at_us>=l.started_at_us+{SETTLE_S * S} AND r.ended_at_us<l.ended_at_us),
  spans AS (SELECT DISTINCT o, l.started_at_us//{S}+{SETTLE_S} AS a, l.ended_at_us//{S} AS z FROM ran JOIN lives l ON l.started_at_us=life),
  screen AS (SELECT s.o, r.owner_key, r.ms, ran.sec IS NOT NULL AS beside FROM spans s JOIN requests r ON r.ts>=s.a AND r.ts<s.z AND r.owner_key IN {quoted(SCREEN_ROUTES)}
    LEFT JOIN ran ON ran.o=s.o AND ran.sec=CAST(floor(r.t0) AS BIGINT)),
  cost AS (SELECT o, sum(ms-n*usual)/3.6e6 AS h FROM (SELECT o, owner_key, sum(ms) FILTER (beside) AS ms, count(*) FILTER (beside) AS n, avg(ms) FILTER (NOT beside) AS usual
    FROM screen GROUP BY 1, 2) GROUP BY o),
  held AS (SELECT s.o, count(ran.sec) AS beside, count(*)-count(ran.sec) AS usual FROM spans s JOIN waited w ON w.sec>=s.a AND w.sec<s.z LEFT JOIN ran ON ran.o=s.o AND ran.sec=w.sec GROUP BY 1),
  days AS (SELECT s.o, count(*)*60 AS s FROM spans s JOIN logged ON minute*60>=s.a AND minute*60<s.z GROUP BY 1),
  busy AS (SELECT o, count(*) AS s FROM ran GROUP BY 1)
SELECT o AS candidate, owners.state, NULL::BIGINT AS since_us, cost.h AS number, greatest(0, held.beside-busy.s*held.usual/nullif(days.s-busy.s, 0))/3600 AS critical_h, days.s/86400 AS days
FROM cost JOIN held USING (o) JOIN days USING (o) JOIN busy USING (o) JOIN owners ON owners.owner_key=o WHERE cost.h IS NOT NULL"""


JUMP_SPANS = f"""WITH {_PRICE_TRACK}
  SELECT owner_key, CASE WHEN ended IS NULL THEN 'open' WHEN goes_on THEN 'jumped again' ELSE 'past' END AS state, greatest(began, getvariable('from_us')) AS since,
    coalesce(ended, getvariable('until_us')) AS until, base_lives FROM jumps WHERE owner_key IN {quoted(SCREEN_ROUTES)} AND coalesce(ended, getvariable('until_us'))>getvariable('from_us')"""

# Open: over the budget in the last life that called it often enough to tell.
_OVER_BUDGET = f"""WITH prices AS MATERIALIZED (SELECT * FROM temp.prices)      -- asked for twice: see _LOGGED_ONCE
  SELECT owner_key, any_value(CASE WHEN newest_p50_ms>={BUDGET_P50_MS} THEN 'open' ELSE 'past' END) AS state FROM ({_ROUTE_BUDGET})
    JOIN (SELECT owner_key, arg_max(p50_ms, started_at_us) AS newest_p50_ms FROM prices WHERE record_kind='request' AND calls>={BUDGET_MIN_CALLS} GROUP BY 1) USING (owner_key)
    JOIN requests USING (owner_key) WHERE owner_key NOT IN {quoted(SCREEN_ROUTES)} GROUP BY 1 ORDER BY sum(ms) DESC, 1 LIMIT 5"""

#: Every part answers candidate, state, since_us, number, critical_h (hours the screen waited because of this alone; NULL:
#: the log cannot say) and days (days of log the hours come from). The ceilings overlap: they are not to be added up.
ISSUE = (
    Part("h of extra wall time", "a price jump of a screen route: its calls above their mean in the healthy lives before it", excess_sql(JUMP_SPANS)),
    Part("h of extra wall time beside it", "a route over the budget: the screen's requests that began while it ran, against the others. A coincidence in time, not an experiment",
         beside_sql(_OVER_BUDGET)),
    Part("h of wall time", "critical: seconds when only such polls were open", f"""WITH {_LOGGED_ONCE}, {_SECONDS}, {_QUIET},
  polls AS (SELECT sum(ms)/3.6e6 AS h FROM requests JOIN quiet ON minute=ended_at_us//60000000 WHERE owner_key IN {quoted(POLLED_ROUTES)}),
  nothing_else AS (SELECT count(*)/3600 AS h FROM (SELECT sec FROM seconds LEFT JOIN quiet q ON q.minute=CAST(floor(ts/60) AS BIGINT) GROUP BY sec
    HAVING bool_and(q.minute IS NOT NULL AND owner_key IN {quoted(POLLED_ROUTES)})))
SELECT 'polling in minutes without one change of a record' AS candidate, 'open' AS state, NULL::BIGINT AS since_us, polls.h AS number, nothing_else.h AS critical_h, {_DAYS} AS days FROM polls, nothing_else WHERE polls.h IS NOT NULL"""),
    Part("s of waiting a start", "seconds the screen waited in the first five minutes above the same life's minutes 30-60; critical: that times the starts", f"""WITH {_SECONDS},
  c AS (SELECT l.started_at_us, any_value(l.ended_at_us-l.started_at_us)/{S} AS lasted, count(sec) FILTER (sec*{S}<l.started_at_us+{300 * S}) AS early,
      count(sec) FILTER (sec*{S}>=l.started_at_us+{1800 * S})/6 AS usual
    FROM lives l LEFT JOIN waited ON sec*{S}>=l.started_at_us AND sec*{S}<least(l.ended_at_us, l.started_at_us+{3600 * S}) WHERE l.started_at_us>=getvariable('from_us') GROUP BY 1),
  m AS (SELECT coalesce(median(usual), 0) AS u FROM c WHERE lasted>=3600),
  x AS (SELECT early-CASE WHEN lasted>=3600 THEN usual ELSE u END AS s FROM c, m)
SELECT 'the first five minutes after a start' AS candidate, 'open' AS state, NULL::BIGINT AS since_us, avg(s) AS number, sum(s)/3600 AS critical_h, {_DAYS} AS days FROM x HAVING count(*)>0"""),
    Part("min of child time", "all but the longest of equal child programs in one request of the screen; critical: the same, as if nothing ran beside", f"""WITH {_BURST_GROUPS}
SELECT 'equal child programs in one request' AS candidate, 'open' AS state, NULL::BIGINT AS since_us, sum(beyond_ms)/6e4 AS number, sum(beyond_ms)/3.6e6 AS critical_h, {_DAYS} AS days
FROM bursts JOIN requests USING (work_id) WHERE owner_key IN {quoted(SCREEN_ROUTES)} HAVING sum(beyond_ms) IS NOT NULL"""),
    Part("versions in 24 h of log", "counted from the first version of the period; nobody waits for it", """WITH v AS (SELECT count(*) AS n, min(ended_at_us) AS since FROM works WHERE owner_key='catalogue:write'),
  d AS (SELECT count(*)/1440 AS days FROM logged, v WHERE minute*60000000+60000000>since)
SELECT 'the writer of the catalogue' AS candidate, 'open' AS state, NULL::BIGINT AS since_us, n/days AS number, 0 AS critical_h, days FROM v, d WHERE n>0"""),
    Part("rebuilds in 24 h of log", "the old records have no edge from a request to the rebuild it waited for", f"""WITH {_LOGGED_ONCE} SELECT 'rebuilds of the views' AS candidate, 'open' AS state, NULL::BIGINT AS since_us,
  count(*)/{_DAYS} AS number, NULL::DOUBLE AS critical_h, {_DAYS} AS days FROM works WHERE owner_key='rebuild:views' HAVING count(*)>0"""),
    Part("s of page stall", f"a page stalled ({CLIENT_STALL_MS} ms frame or long task, or {CLIENT_LONGTASK_MIN_MS} ms of long tasks in a minute) while the server's p95 stayed under {SERVER_FAST_P95_MS} ms and no call reached {SERVER_FAST_MAX_MS} ms or failed",
         f"""WITH {_LOGGED_ONCE},
  c AS (SELECT min(minute_us) AS since FROM now_client_minutes WHERE minute_us>=getvariable('from_us') AND minute_us<getvariable('until_us')),
  d AS (SELECT count(*)/1440 AS days FROM logged, c WHERE c.since IS NOT NULL AND minute*60000000+60000000>c.since),
  stalled AS (SELECT minute, route, {_CLIENT_STALL_MS_EXPR} AS stall_ms FROM client_pages WHERE {_CLIENT_STALLED}),
  {_client_server('stalled')}
SELECT 'page ' || route AS candidate, 'open' AS state, NULL::BIGINT AS since_us, sum(stall_ms)/1000 AS number, sum(stall_ms)/3.6e6 AS critical_h, any_value(d.days) AS days
FROM stalled LEFT JOIN srv USING (minute) LEFT JOIN api USING (minute), d WHERE {_SERVER_FAST} AND d.days>0 GROUP BY route HAVING sum(stall_ms)>0"""),
)

# ---------------------------------------------------------------- asking


def prepare(db: duckdb.DuckDBPyConnection, data_root: Path, *, from_us: int = 0, until_us: int | None = None, offset_s: int = 0, cores: int = 1) -> None:
    """The views and the journal on a connection of ``ultraindex.fresh``. ``offset_s``: how far local time is ahead of UTC,
    only for the marts by day. ``cores``: the processors, where no record of a start says it."""
    for name, value in (("from_us", from_us), ("until_us", time.time_ns() // 1000 if until_us is None else until_us), ("offset_s", offset_s), ("cores", cores)):
        db.execute(f"SET VARIABLE {name}={int(value)}")
    ultraindex.journal(db, data_root)
    db.execute(VIEWS)


def ask(db: duckdb.DuckDBPyConnection, mart: Mart | Part) -> list[dict[str, Any]]:
    found = db.execute(mart.sql)
    names = [c[0] for c in found.description or ()]
    # A slope over one point is «not a number»: nothing was measured, and JSON has no word for it.
    return [{n: None if isinstance(v, float) and not math.isfinite(v) else v for n, v in zip(names, row, strict=True)} for row in found.fetchall()]


def acceptance(db: duckdb.DuckDBPyConnection, route: str, why: str, since_us: int | None = None) -> dict[str, Any]:
    """The journal's entry that takes a route's price for normal: from its open jump on, or from ``since_us``."""
    if since_us is None:
        jumps = next(m for m in GUARDS if m.name == "price_jumps")
        opened = [int(j["started_at_us"]) for j in ask(db, jumps) if j["owner_key"] == route and j["state"] == "open"]
        if not opened:
            raise ultraindex.IndexProblem(f"{route} has no open price jump: name the moment its price is normal from with --since")
        since_us = opened[-1]
    evidence = f"SELECT started_at_us, p50_ms FROM prices WHERE record_kind='request' AND owner_key IN {quoted([route])} AND calls>={JUMP_MIN_CALLS} ORDER BY started_at_us"
    prices = db.execute(evidence).fetchall()
    after = [p for at, p in prices if at >= since_us]
    if not after:
        raise ultraindex.IndexProblem(f"{route} has no server life with {JUMP_MIN_CALLS} calls or more from that moment on: there is no price to accept yet")
    before = [p for at, p in prices if at < since_us]
    return {"candidate": route, "mart": "price_jumps", "hypothesis": why, "evidence_sql": evidence, "metric": "median of a life, ms",
            "value_before": before[-1] if before else after[0], "value_forecast": after[0], "applied_start_us": since_us, "accepted_as_normal": True}


def issue(db: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """The candidates of all parts: open ones first, by the hours of the screen's waiting they cost in a day of log."""
    rows = []
    for part in ISSUE:
        for row in ask(db, part):
            critical, days = row["critical_h"], row["days"]
            rows.append({**row, "critical_h_per_24h": critical / days if critical is not None and days else None, "unit": part.unit, "how": part.words})
    rows.sort(key=lambda r: (r["state"] != "open", -(r["critical_h_per_24h"] or 0), r["candidate"], r["since_us"] or 0))
    return rows
