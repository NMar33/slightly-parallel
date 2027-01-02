"""DuckDB view materialisation over the agents filesystem.

Design notes
------------
- Filesystem is the source of truth. DuckDB is a disposable in-memory cache.
- One canonical view per entity in the ``entities`` registry. Each view is
  built header-aware from the CSVs that actually exist (mutual file at the
  data root, plus per-project overlays for goals/decisions/activity), so
  legacy column layouts keep working and endpoint code always sees one
  canonical schema.
- ``view_mtime`` = max(mtime of all source files). ETag = sha256(view_mtime,
  endpoint_name). Moved by a rebuild that found something new.
- Reads are cheap. A rebuild is incremental: a table is built again only
  when a file behind it changed (see ``ViewStore``).
- Missing project or missing CSV degrades to a typed empty view — never 500.
"""

from __future__ import annotations

import errno
import importlib.util
import json
import logging
import os
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Iterable, Iterator, cast

import duckdb

from . import request_profile, ultralog
from .worklocks import WorkCondition, WorkLock, WorkRLock
from .csvio import csv_escape
from .file_safety import given_path
from . import chatstore, membership_fold, memberships
from .data_root import home_data_root, named_data_root
from .entities import ENTITIES, KNOWN_FILES, LEDGERS, Entity
from .hookshared import BOARD_LANES_FILE


def _cache_missing_pandas() -> None:
    """Cache an absent pandas module per Python Language Reference §5.3.1.

    DuckDB's C++ parameter binder calls PyImport_ImportModule("pandas") twice
    per bound SQL parameter; without a negative entry in sys.modules, every
    bind walks sys.path with os.stat under the GIL. Environments with pandas
    installed are left untouched.
    """
    if "pandas" not in sys.modules:
        try:
            spec = importlib.util.find_spec("pandas")
        except (ImportError, ValueError):
            return
        if spec is None:
            sys.modules.setdefault("pandas", cast(Any, None))


_cache_missing_pandas()

log = logging.getLogger("sp.db")

_REPO_ROOT = Path(__file__).resolve().parents[2]

# A rebuild over this is named slow in the log (logbook.py has the request bar).
SLOW_REBUILD_MS = 2000
#: The warm build (ViewStore.warm) hands the interpreter to the request
#: threads this often (Python's default is 5 ms) …
WARM_SWITCH_INTERVAL_S = 0.0005
#: … and rests after each chat this many times as long as its parse took …
WARM_REST_RATIO = 3.0
#: … at most this long.
WARM_REST_MAX_S = 1.0
# The switch interval is the process's: warm builds may overlap (a folder
# switch while the old store's warm build runs). The first one in sets the
# short interval and keeps the default; the last one out restores it.
_GENTLE_LOCK = threading.Lock()
_gentle_runs = 0
_gentle_default = 0.0


def _gentle_enter() -> None:
    global _gentle_runs, _gentle_default
    with _GENTLE_LOCK:
        if _gentle_runs == 0:
            _gentle_default = sys.getswitchinterval()
            sys.setswitchinterval(WARM_SWITCH_INTERVAL_S)
        _gentle_runs += 1


def _gentle_leave() -> None:
    global _gentle_runs
    with _GENTLE_LOCK:
        _gentle_runs -= 1
        if _gentle_runs == 0:
            sys.setswitchinterval(_gentle_default)
# A project move may update any of these alongside the task and its history.
_TASK_LEDGERS = tuple(entry for entry in LEDGERS if entry[1] in {
    "task_events.csv", "task_notes.csv", "task_evidence.csv", "story_requests.csv",
    "story_images.csv", "milestone_tasks.csv", "task_topics.csv",
    "task_agent_state.csv", "task_assessments.csv", "task_handover_items.csv",
    "task_entries.csv", "task_item_comments.csv", "control_center_batches.csv",
    "task_participants.csv",
})
_TASK_SOURCES = {ENTITIES["task"].view: ENTITIES["task"].csv, **{view: csv for view, csv, _ in _TASK_LEDGERS}}



#: The shipped test data: the end-to-end tests and the tools serve a copy of it.
FIXTURES = _REPO_ROOT / "fixtures"

def default_data_root() -> Path:
    """Resolve the data root from the environment at call time.

    Order: ``SP_DATA_ROOT`` → ``SCAN_DATA_ROOT`` (the product's former
    name, in every operator's .env) → ``DATA_ROOT`` (older still) →
    ``~/.slightly-parallel``. The new name is read first and the old ones keep
    working: nobody's .env breaks.
    """
    named = named_data_root(os.environ)
    return Path(named).expanduser() if named else home_data_root()


def make_data_root(root: Path) -> bool:
    """Make the data root when it is not there yet: an empty folder, which
    the server fills with the example project on its first start
    (example.py). A folder that is there, even empty, is left alone: it is
    the user's. True when made."""
    if root.exists():
        return False
    root.mkdir(parents=True)
    return True


# ---------------------------------------------------------------------------
# Schema-normalising CSV loaders
# ---------------------------------------------------------------------------
#
# Users point Slightly Parallel at their own data, and per-project CSVs have shipped in
# two layouts over time:
#
#   canonical goals.csv    ⇒ id, goal_text, parent_goal_id, related, time_est,
#                            confidence_pct, success_comment, created_date,
#                            agent_id, status, retro_date, retro_notes
#   canonical decisions.csv⇒ id, decision_text, rationale, source, agent_id,
#                            related_goal_id, tags, created_date
#   canonical activity_log ⇒ id, agent_id, activity_type, duration_min,
#                            files_touched, related_goal_id, created_date
#
#   legacy decisions.csv   ⇒ ... date ... (instead of created_date), no tags
#   legacy activity_log    ⇒ date, start_time, end_time, duration_min,
#                            goal_id, summary, agent_id (no id/type/files)
#
# Instead of assuming one layout (and crashing DuckDB's binder on the other),
# we read each file's header row and build the SELECT from the columns that
# actually exist: legacy names are mapped to canonical ones, and columns that
# are absent are synthesised with stable defaults. Endpoint code therefore
# always sees one canonical schema regardless of what is on disk.


def _read_csv_header(path: Path) -> list[str]:
    """First row of a CSV as a list of column names ([] on any error)."""
    import csv as _csv

    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            row = next(_csv.reader(fh), [])
    except (OSError, UnicodeDecodeError, _csv.Error) as exc:
        # A torn or mis-encoded file must degrade to "no columns", never
        # sink the caller — one bad CSV used to stop the server booting.
        log.warning("unreadable CSV header %s: %s", path, exc)
        return []
    return [c.strip() for c in row if c.strip()]


def _q(col: str) -> str:
    """Quote a column identifier for DuckDB."""
    return '"' + col.replace('"', '""') + '"'


def _first(header: set[str], *candidates: str) -> str | None:
    """First candidate column present in the header, else None."""
    for c in candidates:
        if c in header:
            return c
    return None


def _text_expr(header: set[str], *candidates: str, default: str = "''") -> str:
    """COALESCE(col, '') for the first present candidate, else the default."""
    col = _first(header, *candidates)
    return f"COALESCE({_q(col)}, '')" if col else default


def _from_clause(path: Path) -> str:
    # Dialect is stated explicitly (comma + double-quote) and strict mode is
    # off: DuckDB's sniffer hard-fails on files with mixed \r\n and \n line
    # endings, which older Slightly Parallel versions could produce, and lenient
    # parsing keeps such legacy rows readable (needs duckdb >= 1.2).
    return (
        f"FROM read_csv_auto('{_sql_escape(str(path))}', "
        "header=True, all_varchar=True, ignore_errors=True, "
        "delim=',', quote='\"', escape='\"', strict_mode=false)"
    )


def _default_if_blank(qcol: str | None, default: str) -> str:
    """Column value, falling back to `default` when NULL/'' or column absent."""
    if qcol is None:
        return f"'{default}'"
    return f"COALESCE(NULLIF({qcol}, ''), '{default}')"


def _derived_retro_outcome(h: set[str]) -> str:
    """Infer hit/miss/mixed from retro_notes prose when no explicit column."""
    if "retro_notes" not in h:
        return "'unknown'"
    rn = _q("retro_notes")
    return f"""CASE
        WHEN {rn} IS NULL OR {rn} = '' THEN 'unknown'
        WHEN regexp_matches(LOWER({rn}), '\\bhit\\b') THEN 'hit'
        WHEN regexp_matches(LOWER({rn}), '\\bmiss\\b') THEN 'miss'
        WHEN regexp_matches(LOWER({rn}), '\\bmixed\\b') THEN 'mixed'
        ELSE 'unknown'
    END"""


def _synth_activity_id(h: set[str]) -> str:
    """Stable synthetic id for legacy activity rows that carry none."""
    return (
        "md5(concat_ws('|', "
        f"{_text_expr(h, 'agent_id')}, {_text_expr(h, 'created_date', 'date')}, "
        f"{_text_expr(h, 'start_time')}, {_text_expr(h, 'summary')}))"
    )


def _entity_col_expr(
    ent: Entity, col: str, h: set[str], project_code: str | None
) -> str:
    """SQL expression producing canonical column `col` from header set `h`."""
    if col == "project" and project_code is not None:
        return f"'{_sql_escape(project_code)}'"
    src = _first(h, col, *ent.aliases.get(col, ()))
    qsrc = _q(src) if src else None

    # Semantically-loaded columns get explicit fallbacks so downstream
    # Literal-typed models never see blank values.
    if ent.name == "goal" and col == "status":
        return _default_if_blank(qsrc, "unknown")
    if ent.name == "goal" and col == "retro_outcome":
        return _default_if_blank(qsrc, "unknown") if src else _derived_retro_outcome(h)
    if ent.name == "decision" and col == "source":
        return _default_if_blank(qsrc, "explicit")
    if ent.name == "activity" and col == "activity_type":
        return _default_if_blank(qsrc, "work")
    if ent.name == "activity" and col == "id" and src is None:
        return _synth_activity_id(h)

    if src is None:
        return f"CAST(NULL AS {ent.sql_type(col)})"
    if ent.sql_type(col) != "VARCHAR":
        return f"TRY_CAST({qsrc} AS {ent.sql_type(col)})"
    return _q(src)


def _entity_select(
    ent: Entity, path: Path, project_code: str | None = None
) -> str | None:
    """Header-aware SELECT normalising one CSV to the entity's view schema."""
    h = set(_read_csv_header(path))
    if not h:
        return None
    exprs = [
        f"{_entity_col_expr(ent, col, h, project_code)} AS {_q(col)}"
        for col in ent.view_columns
    ]
    return "SELECT\n    " + ",\n    ".join(exprs) + "\n" + _from_clause(path)


def _wrap_goal_children(ent: Entity, src_sql: str) -> str:
    """Wrap the goals union so ``children_n`` is computed, not stored."""
    cols = ", ".join(
        f"COALESCE(c.n, 0) AS {_q(col)}" if col == "children_n" else f"s.{_q(col)}"
        for col in ent.view_columns
    )
    return f"""
WITH src AS ({src_sql})
SELECT {cols}
FROM src s
LEFT JOIN (
    SELECT parent_goal_id AS pid, COUNT(*) AS n
    FROM src
    WHERE parent_goal_id IS NOT NULL AND parent_goal_id <> ''
    GROUP BY parent_goal_id
) c ON c.pid = s.id
"""


def _empty_entity_sql(ent: Entity) -> str:
    """Typed zero-row view so queries never hit unknown-column binder errors."""
    cols = ", ".join(
        f"CAST(NULL AS {ent.sql_type(c)}) AS {_q(c)}" for c in ent.view_columns
    )
    return f"SELECT {cols} WHERE FALSE"


# scans.csv lives at data_root / "scans.csv" and is append-only across all
# projects (SCAN pyramid entries). Cast numeric columns; force VARCHAR on
# everything else so DuckDB doesn't guess types from a short header sample.
_SCANS_SELECT = """
SELECT
    id                             AS id,
    CAST(created_date AS VARCHAR)  AS created_date,
    COALESCE(CAST(created_time AS VARCHAR), '') AS created_time,
    COALESCE(project, '')          AS project,
    COALESCE(agent_id, '')         AS agent_id,
    COALESCE(l1, '')               AS l1,
    COALESCE(TRY_CAST(files_n AS INTEGER), 0)     AS files_n,
    COALESCE(TRY_CAST(lines_add AS INTEGER), 0)   AS lines_add,
    COALESCE(TRY_CAST(lines_del AS INTEGER), 0)   AS lines_del,
    COALESCE(TRY_CAST(decisions_n AS INTEGER), 0) AS decisions_n,
    COALESCE(scope, '')            AS scope,
    COALESCE(md_ref, '')           AS md_ref
FROM read_csv_auto('{path}', header=True, all_varchar=True, ignore_errors=True,
                   delim=',', quote='"', escape='"', strict_mode=false)
"""


def _ndjson_line(keys: list[str], row: tuple | list) -> str:
    """One row as the JSON object line ViewStore._bulk_insert hands DuckDB."""
    return json.dumps(dict(zip(keys, row)), ensure_ascii=False)


def _shape(con: duckdb.DuckDBPyConnection, relation: str) -> list[tuple[str, str]]:
    """A relation's columns and types, read without reading its rows."""
    cur = con.execute(f"SELECT * FROM {relation} LIMIT 0")
    return [(d[0], str(d[1])) for d in cur.description or ()]


def _sql_escape(path: str) -> str:
    return path.replace("'", "''")


# ---------------------------------------------------------------------------
# ViewStore
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProjectFolder:
    code: str
    path: Path
    goals_csv: Path | None
    decisions_csv: Path | None
    activity_csv: Path | None
    log_md: Path | None
    chats_root: Path | None
    closed: bool = False   # it could not be opened: nothing is known of what it holds

    @classmethod
    def discover(cls, path: Path) -> "ProjectFolder":
        def _if_exists(p: Path) -> Path | None:
            return p if p.exists() else None

        # Raises for a folder that cannot be entered. From Python 3.14 on Path.exists only says no then.
        os.stat(os.path.join(path, "."))
        return cls(
            code=path.name,
            path=path,
            goals_csv=_if_exists(path / "goals.csv"),
            decisions_csv=_if_exists(path / "decisions.csv"),
            activity_csv=_if_exists(path / "activity_log.csv"),
            log_md=_if_exists(path / "log.md"),
            chats_root=_if_exists(chatstore.chats_in(path)),
        )



# Every file a reader depends on that is not behind a view, in one place.
# A write to one moves the store's stamp (and every ETag keyed on it) the
# same way a write to a view's CSV does; nothing else has to remember it.
FILE_SOURCES: tuple[str, ...] = (
    "marks.csv",        # the ★ (marklib.py)
    "done.csv",         # #done in a chat (donelib.py): statistics and analytics read it
    "now.csv",          # the #now cards the server wrote (nowlib.py): the task thread reads it
    BOARD_LANES_FILE,   # operator lanes with or without cards
)
# Documents kept as numbered versions under a project (versioned.py).
VERSIONED_KINDS: tuple[str, ...] = ("map",)


# time_blocks — the one time axis every consumer reads: derived sessions
# unioned with externally-posted activity rows.
_TIME_BLOCKS_SQL = """CREATE OR REPLACE VIEW time_blocks AS
    SELECT id, project, agent_id, created_date, start_time, end_time,
           duration_min, l1 AS summary, 'session' AS activity_type,
           turns_n, agent_min, waiting_min
    FROM sessions
    UNION ALL
    -- A posted activity block is the work itself: all of it is agent time.
    SELECT id, project, agent_id, created_date, start_time, end_time,
           duration_min, summary, activity_type,
           CAST(NULL AS INTEGER) AS turns_n,
           duration_min AS agent_min, CAST(0 AS INTEGER) AS waiting_min
    FROM activity_mutual"""


class _FullWalkNeeded(Exception):
    """A partial walk met something it cannot place (a new or gone chat, an
    unreadable meta): the build walks every file instead."""


@dataclass(frozen=True)
class _ChatBlock:
    """One chat's rows in the published per-chat tables (ViewStore._chat_layout)."""
    key: str
    parse: tuple
    acts_from: float
    counts: dict[str, int]
    # The cluster of each of the chat's turn prints, in order (turn_prints).
    groups: tuple[str, ...] = ()
    # Per table, the chat's rows as runs of one session each, in order:
    # (session id, rows, digest of the rows). None until the chat changes
    # once after a full build (_session_runs).
    runs: dict[str, tuple[tuple[str, int, bytes], ...]] | None = None


#: Bytes of the digest that tells a session's rows from the published ones.
RUN_DIGEST_BYTES = 16


def _session_runs(rows: list[tuple], at: int) -> tuple[tuple[str, int, bytes], ...] | None:
    """A chat's rows of one table as (session id, rows, digest) runs, or None
    when one session's rows are not together. The digest is of the rows
    themselves, so two runs with one digest are the same rows (a turn changes
    the chat's last session, and only it is staged again)."""
    import hashlib

    runs: list[tuple[str, int, bytes]] = []
    seen: set[str] = set()
    start = 0
    for i in range(1, len(rows) + 1):
        if i < len(rows) and rows[i][at] == rows[start][at]:
            continue
        sid = str(rows[start][at])
        if sid in seen:
            return None
        seen.add(sid)
        runs.append((sid, i - start, hashlib.blake2b(repr(rows[start:i]).encode("utf-8"), digest_size=RUN_DIGEST_BYTES).digest()))
        start = i
    return tuple(runs)


def _add_piece(pieces: list[tuple[str, int, int]], piece: tuple[str, int, int]) -> None:
    """Append (source, first row, rows) to a table's pieces, joining it to
    the last one when it continues it."""
    if not piece[2]:
        return
    last = pieces[-1] if pieces else None
    if last is not None and last[0] == piece[0] and last[1] + last[2] == piece[1]:
        pieces[-1] = (last[0], last[1], last[2] + piece[2])
    else:
        pieces.append(piece)


@dataclass(frozen=True)
class TaskAppend:
    """The file versions observed under the writer lock around one task insertion."""

    before: tuple
    after: tuple
    row: dict
    prefix: bytes

    def matches(self, path: Path, version: tuple) -> bool:
        """Only a single canonical CSV record appended to the published inode."""
        prior, row = self.before, self.row
        if version != self.after or len(prior[0]) != 4 or len(version[0]) != 4 or prior[0][3] != version[0][3]:
            return False
        columns = ENTITIES["task"].columns
        record = (",".join(csv_escape(row.get(c)) for c in columns) + "\n").encode("utf-8")
        if version[0][2] - prior[0][2] != len(record) or list(columns) != _read_csv_header(path):
            return False
        # Use the full CSV reader for multiline or oversized fields and for a
        # legacy tail without a newline. External edits use the regular rebuild.
        if len(record) > 1024**2 or b"\r" in record or b"\n" in record[:-1] or b"\0" in record:
            return False
        if not self.prefix.endswith(b"\n"):
            return False
        try:
            with path.open("rb") as source:
                return source.read(len(self.prefix)) == self.prefix and source.read(len(record) + 1) == record
        except OSError:
            return False


@dataclass(frozen=True)
class _Publication:
    revision: int
    mtime: float
    stamps: dict[str, float]
    projects: list[ProjectFolder]
    agents: list[dict[str, Any]] | None
    errors: list[dict[str, str]]


@dataclass
class _PublishedRead:
    cursor: duckdb.DuckDBPyConnection
    metadata: _Publication
    owners: int = 1


class _ReadRequest:
    def __init__(self, store: ViewStore):
        self.store: ViewStore | None = store
        self.lock = WorkLock("read")
        self.snapshot: _PublishedRead | None = None

    def pinned(self, store: ViewStore) -> _PublishedRead:
        if self.snapshot is None:
            self.snapshot = store._pin_read()
        return self.snapshot

    def reset(self, *, end: bool = False) -> None:
        with self.lock:
            if end:
                # Child tasks can inherit this ContextVar and outlive the
                # request. Leave them neither a snapshot nor an old store.
                self.store = None
            if self.snapshot is not None:
                self.snapshot.owners -= 1
                if not self.snapshot.owners:
                    self.snapshot.cursor.close()
                self.snapshot = None


_request_read: ContextVar[_ReadRequest | None] = ContextVar("view_read_request", default=None)


class ViewStore:
    """Owns the DuckDB connection + a per-endpoint mtime hash.

    An HTTP request uses one DuckDB read transaction and the metadata of
    that publication. SQL and row conversion run outside the shared lock.
    A rebuild makes staging tables on its own cursor and publishes the
    tables and their metadata together under the lock.

    A rebuild is incremental: a table is built again only when a file behind
    it changed (its time, size or inode — ``_file_sig``), and the tables
    derived from the chats only when a chat did. A task update rebuilds the
    task tables and nothing else; a rebuild after nothing moved rebuilds
    nothing.
    """

    def __init__(self, data_root: Path | None = None, *, build: bool = True):
        """``build=False``: no first build here; the caller loads the
        catalogue on disk (disk_catalogue.load) or calls rebuild() itself."""
        self.data_root = Path(data_root) if data_root else default_data_root()
        from .storage_sync import StorageSync
        self.storage_sync: StorageSync | None = None
        self._lock = WorkRLock("view")
        self._con = self._connect()
        self._con.execute("CREATE TABLE _sp_publication (revision BIGINT); INSERT INTO _sp_publication VALUES (0)")
        # The reader factory never executes statements on its own connection.
        self._reader = self._con.cursor()
        self._published = _Publication(0, 0.0, {}, [], None, [])
        self._publishing: _Publication | None = None
        # What each table was last built from, and the errors that build
        # recorded (kept, so a table not rebuilt still reports its damage).
        self._sigs: dict[str, tuple] = {}
        self._view_errors: dict[str, list[dict[str, str]]] = {}
        # The project folders that could not be opened at the last look: each is logged once.
        self._closed_projects: set[str] = set()
        self._closed_lock = threading.Lock()
        # What the last session derivation was built from — see _chats_signature.
        self._chats_sig: tuple | None = None
        # chat path → (its stat and settings, its sessions); see _derive.
        self._chat_cache: dict[str, tuple[tuple, list]] = {}
        # chat path → its sessions with what each was made from; a chat that
        # gains a turn makes only its last one again (sessions.group_sessions).
        self._built_chats: dict[str, dict[str, tuple[bytes, Any]]] = {}
        # The published per-chat tables as blocks, one per chat in the order
        # _derive reads them: (chat, its parse from _chat_cache, the turn its
        # commands act from, rows per table). A build replaces only the blocks
        # of the chats that changed (_materialize_sessions); None: the next
        # build writes every table in full.
        self._chat_layout: list[_ChatBlock] | None = None
        self._staged_layout: list[_ChatBlock] | None = None
        self._turn_clusters: Any = None
        # What changed since the last build, as the watcher and the capture
        # hooks report it (note_watch_event, note_chat_changed): chat folders,
        # or «unknown» for anything else. A build that knows every change
        # reads only those chats' files (a partial walk); any doubt, and at
        # least every FULL_WALK_EVERY_S, walks every file.
        self._changes_lock = threading.Lock()
        self._changed_chats: set[Path] = set()
        # Source files outside the chats that moved (their area's stamp
        # moves; their views rebuild by their own signatures), and whether
        # a file no build reads moved (it needs a build, not a walk).
        self._changed_sources: set[Path] = set()
        self._changed_other = False
        self._changes_unknown = True
        self._full_wanted = False
        # Only while the ultra-log is on: the work that told of a changed chat last, and of those that
        # asked for the next build the first, or the first that wants the full walk: (full, work).
        self._told_by = ""
        self._asker: tuple[bool, str] | None = None
        self._last_full_walk = 0.0
        # The build under way: whether it must walk every file, and the
        # chats a partial walk reads (None: every file). Attributes, not
        # arguments, so the build methods keep their signatures.
        self._next_build_full = True
        self._next_build_asker: tuple[bool, str] | None = None
        self._build_told_by = ""
        # The record of the build under way, and the files that made it: by name, how many.
        self._build_work: request_profile.Counts | None = None
        self._build_sources: Counter[str] = Counter()
        self._partial: set[Path] | None = None
        self._partial_sources: set[Path] = set()
        # The last full walk's results, kept for partial walks: each chat
        # file in the chats signature, the stamps collected, the skill uses.
        self._sig_entries: dict[str, tuple[tuple, tuple[str, float, int]]] = {}
        self._last_stamps: dict[str, float] | None = None
        self._uses_cache: dict[str, tuple[Any, Any, list[tuple]]] = {}
        # chat path → its stamps, its #think tags and its #p1 / #p2 / #p3 tags (sessions.stored_command_tags);
        # read and changed only under command_tags_lock. command_tags_known: the early read
        # after a start is done (taskreview.read_command_tags).
        self.command_tag_cache: dict[Path, tuple[tuple, tuple[list[dict[str, Any]], list[dict[str, Any]]]]] = {}
        self.command_tags_known = False
        # chat path → its stamps and the session of each turn, for chats with new tags (sessions.with_session_ids).
        self.chat_sessions: dict[Path, tuple[tuple, dict[tuple[int, str], str]]] = {}
        self.early_read_lock = threading.Lock()   # one early read at a time, where it takes turns with a restore
        self.command_tags_lock = threading.Lock()
        # file path → the area its change is felt in; see _collect_stamps.
        self._area_memo: dict[str, str] = {}
        # The tables the build under way made (the ``__n`` copies the swap
        # renames), and the errors each recorded; see _rebuild_inner.
        self._built: dict[str, tuple] = {}
        self._built_errors: dict[str, list[dict[str, str]]] = {}
        # The areas those tables belong to; a rebuilt table moves its area's
        # stamp even when no mtime grew (see _rebuild_inner).
        self._built_areas: set[str] = set()
        # The catalogue on disk (disk_catalogue.py): set by the server only,
        # told after each publication.
        self.disk_catalogue: Any = None
        # Per-version caches the chat pages keep (produced.posts,
        # task_mentions, marks): (view_mtime, value).
        self._tab_relations: tuple[tuple, tuple] | None = None
        self._terminal_recent_turns: tuple[tuple, dict[str, tuple[int, float]]] | None = None
        self._mentions_cache: tuple[float, dict[str, int]] | None = None
        self._marks_cache: tuple[float, dict[str, dict[str, int]]] | None = None
        self._posts_cache: tuple[float, dict[str, list[tuple[str, str, str]]]] | None = None
        # One build at a time, off the read lock — see rebuild().
        self._build_cv = WorkCondition("build")
        # Cached queries can continue during restore. Builds must close the
        # live source files first so Windows can rename their directories.
        self.source_files_lock = WorkLock("source_files")
        self.task_sources_lock = WorkLock("task_sources")
        self._building = False
        self._requested = 0
        self._completed = 0
        self._build_done_at = float("-inf")
        # The next build parses every chat although the chats signature did
        # not move: set by warm() after a catalogue was loaded from disk,
        # whose tables came without the parse behind them.
        self._rederive = False
        # The build under way is the warm build: it rests between chats (warm()).
        self._gentle = False
        self._building_for = 0
        self._warm_wake = threading.Event()
        # The catalogue version a start loaded from disk; None: built.
        self.loaded_version: int | None = None
        # Set by the server when it lets this store go (a stop, another data
        # folder): a warm build not yet begun, and what waits for it, is skipped.
        self.closed = False
        if build:
            self.rebuild()

    @staticmethod
    def _connect() -> duckdb.DuckDBPyConnection:
        con = duckdb.connect(":memory:")
        # One thread: every query runs on the caller's. The data is small,
        # and handing tiny queries to workers costs more than it saves — a
        # rebuild of the real root is ~210 ms on one thread against ~310 on
        # four (2026-09-25). Left alone, DuckDB starts one worker per core.
        con.execute("SET threads TO 1")
        return con

    # ------------------------------------------------------------------
    # Rebuild / invalidate
    # ------------------------------------------------------------------

    def _projects_root(self) -> Path:
        return self.data_root / "projects"

    def _scans_csv(self) -> Path:
        return self.data_root / "scans.csv"

    def _snapshots_dir(self) -> Path:
        return self.data_root / "snapshots"

    def _mutual_csv_path(self, ent: Entity) -> Path:
        return self.data_root / ent.csv

    def _discover_projects(self) -> list[ProjectFolder]:
        root = self._projects_root()
        if not root.exists():
            return []
        out: list[ProjectFolder] = []
        for p in sorted(root.iterdir()):
            if not chatstore.is_project_name(p.name):
                continue
            try:
                if not p.is_dir():
                    continue
                out.append(ProjectFolder.discover(p))
            except FileNotFoundError:
                continue   # gone since the folders were listed
            except PermissionError as exc:
                # One closed folder must not stop the others. The project stays, with nothing in it to read.
                out.append(ProjectFolder(p.name, p, None, None, None, None, None, closed=True))
                with self._closed_lock:
                    new = p.name not in self._closed_projects
                    self._closed_projects.add(p.name)
                if new:
                    log.warning("project folder %s cannot be opened, its chats are left out until it can: %s", p.name, exc)
            else:
                with self._closed_lock:
                    self._closed_projects.discard(p.name)
        return out

    # The files of a chat that session derivation reads. Not usage.jsonl or
    # quote-index.jsonl: no session is derived from them, and the hook appends
    # to them every turn. quote-spans.jsonl IS signed because it changes which
    # #tags fire when sessions.py parses chat.md.
    _SIGNED_CHAT_FILES = ("meta.json", "chat.md", "skills.jsonl", "work.jsonl", "turns.jsonl", "quote-spans.jsonl")

    def _chat_entries(self, chat: Path, into: dict[str, tuple[tuple, tuple[str, float, int]]]) -> None:
        project, agent = chatstore.project_folder_of(chat), chat.name
        try:
            names = os.listdir(chat)
        except OSError:   # gone, or closed: it has nothing to read
            return
        for name in sorted(names):
            if name not in self._SIGNED_CHAT_FILES:
                continue
            f = chat / name
            try:
                st = f.stat()
            except OSError:
                continue
            into[str(f)] = ((project, agent, f.name), (str(f), st.st_mtime, st.st_size))

    def _chats_signature(self, projects: Iterable[ProjectFolder], partial: set[Path] | None = None) -> tuple:
        """What session derivation actually depends on: the chat logs, the
        agent metas, skill uses and turn times beside them, and the gap setting. Parsing every
        transcript costs ~300 ms, so a rebuild triggered by a task write —
        which cannot change any of this — should skip it.

        A partial walk re-reads only the chats in ``partial`` and keeps the
        last walk's entries for the others; both order the entries the same
        way (project, chat, file), so the two signatures compare equal."""
        from . import app_settings
        if partial is None:
            entries: dict[str, tuple[tuple, tuple[str, float, int]]] = {}
            for pf in projects:
                if pf.chats_root is None:
                    continue
                for _p, _a, chat in chatstore.iter_chats(self.data_root, pf.code):
                    self._chat_entries(chat, entries)
        else:
            entries = dict(self._sig_entries)
            for chat in partial:
                if not os.path.isdir(chat):   # also when its project was closed just now
                    raise _FullWalkNeeded()
                inside = str(chat) + os.sep
                for key in [k for k in entries if k.startswith(inside)]:
                    del entries[key]
                self._chat_entries(chat, entries)
        self._sig_entries = entries
        gap = app_settings.load(self.data_root).get("sessions.gap_minutes", 30)
        return (tuple(entry for _, entry in sorted(entries.values())), gap)

    # Where a file's change is felt. The browser asks for the stamps and
    # reloads only the pages that read that area; a file nobody has placed
    # counts as "rest", which every page listens to.
    @staticmethod
    def _area(rel: Path) -> str:
        parts = rel.parts
        if parts and parts[0] == "projects":
            if chatstore.is_chat_file(rel):
                return "chats"
            if "architecture" in parts:
                return "scans"
            return "rest"
        n = parts[0].lower() if parts else ""
        # Which projects list a chat: a join changes the chat
        # pages, as a chat's own file does.
        if n == membership_fold.LEDGER:
            return "chats"
        if any(w in n for w in ("task", "sprint", "milestone", "evidence", "story", "board", "time_")):
            return "tasks"
        if any(w in n for w in ("scan", "snapshot", "file", "architecture")):
            return "scans"
        return "rest"

    # The files of a chat _collect_stamps notes (chat.md moves the chats
    # stamp through the derived tables instead).
    _STAMPED_CHAT_FILES = ("meta.json", "skills.jsonl", "work.jsonl", "usage.jsonl")

    def _collect_chat_stamps(self, chats: set[Path]) -> dict[str, float]:
        """The last walk's stamps, moved by these chats' files and the
        sources noted outside the chats only. A noted source that is gone
        needs the full walk: a deletion can lower no stamp here."""
        stamps = dict(self._last_stamps or {"chats": 0.0, "tasks": 0.0, "scans": 0.0, "rest": 0.0})
        told = [(chat / name, False) for chat in chats for name in self._STAMPED_CHAT_FILES]
        told += [(f, True) for f in self._partial_sources]
        for f, required in told:
            try:
                m = f.stat().st_mtime
            except OSError:
                if required:
                    raise _FullWalkNeeded() from None
                continue
            key = str(f)
            area = self._area_memo.get(key)
            if area is None:
                try:
                    area = self._area(f.relative_to(self.data_root))
                except ValueError:
                    area = "rest"
                self._area_memo[key] = area
            if m > stamps.get(area, 0.0):
                stamps[area] = m
        return stamps

    def _collect_stamps(self, projects: Iterable[ProjectFolder]) -> dict[str, float]:
        """max(mtime) per area across every source file we materialise."""
        stamps = {"chats": 0.0, "tasks": 0.0, "scans": 0.0, "rest": 0.0}
        root = self.data_root

        areas = self._area_memo

        def note(f: Path, fixed_area: str | None = None) -> None:
            try:
                m = f.stat().st_mtime
            except OSError:
                return
            # A file's area never changes: worked out once per path.
            key = str(f)
            area = fixed_area or areas.get(key)
            if area is None:
                try:
                    area = self._area(f.relative_to(root))
                except ValueError:
                    area = "rest"
            areas[key] = area
            if m > stamps[area]:
                stamps[area] = m

        def note_directory(folder: Path, pattern: str, area: str) -> None:
            # Files here share one area. A directory entry supplies its
            # path and stat without building a Path for each detail file.
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if fnmatch(entry.name, pattern):
                            try:
                                m = entry.stat().st_mtime
                            except OSError:
                                continue
                            areas[entry.path] = area
                            if m > stamps[area]:
                                stamps[area] = m
            except (FileNotFoundError, NotADirectoryError, PermissionError):
                return

        for pf in projects:
            for f in (pf.goals_csv, pf.decisions_csv, pf.activity_csv, pf.log_md):
                if f is not None:
                    note(f)
            if pf.chats_root is not None:
                # skills.jsonl and work.jsonl are appended by the hook after
                # meta.json is written; each feeds a table of its own.
                # usage.jsonl too: the chat viewer's turns carry it.
                for _p, _a, chat in chatstore.iter_chats(self.data_root, pf.code, sort=False):
                    for name in self._STAMPED_CHAT_FILES:
                        note(chat / name, "chats")
            # The architecture page: markdown versions under the project,
            # written by an MCP tool and by no CSV. Without them here, a new
            # version left view_mtime where it was and every page that keys
            # its ETag off view_mtime answered 304 with the old picture.
            arch = pf.path / "architecture"
            note_directory(arch, "*.md", "scans")
            # Versioned documents beside it (versioned.py): the map's versions.
            for kind in VERSIONED_KINDS:
                d = pf.path / kind
                note_directory(d, "v*.*", self._area(d.relative_to(root)))
        # scans.csv + snapshots/*.md live outside per-project trees.
        scans = self._scans_csv()
        if scans.exists():
            note(scans)
        snap_dir = self._snapshots_dir()
        note_directory(snap_dir, "*.md", self._area(snap_dir.relative_to(root)))
        # Mutual CSVs + their MD detail folders live at data_root. If any of
        # them changes, view_mtime MUST bump so ETag invalidates browser
        # cache — otherwise mutations return stale 304 responses.
        mutual_files = [self._mutual_csv_path(ent) for ent in ENTITIES.values()]
        mutual_files.extend(self.data_root / csv_name for _, csv_name, _ in LEDGERS)
        # Files read directly, not through a view — they still decide what
        # an answer holds, so they move the stamp like a view's CSV does.
        mutual_files.extend(self.data_root / name for name in FILE_SOURCES)
        for csv in mutual_files:
            if csv.exists():
                note(csv)
        # JSON ledgers at the data root — sets, where sets and skills are
        # written, the examples marker. A write to one of them changes what
        # endpoints answer, so it must bump view_mtime like a CSV does.
        for js in self.data_root.glob("*.json"):
            note(js)
        for ent in ENTITIES.values():
            detail_dir = self.data_root / ent.detail_dir
            note_directory(detail_dir, "*.md", self._area(detail_dir.relative_to(root)))
        # A note's versions sit one folder down (note_details/<nt>/vNNN.md).
        notes_dir = self.data_root / ENTITIES["note"].detail_dir
        note_area = self._area(notes_dir.relative_to(root))
        for folder in notes_dir.glob("*"):
            note_directory(folder, "v*.md", note_area)
        return stamps

    # A partial walk trusts the changes it was told about. At least this
    # often every file is walked again, so a change nobody reported (a
    # lost hook signal and a lost watcher event) shows within this time.
    FULL_WALK_EVERY_S = 120.0

    def note_chat_changed(self, folder: Path) -> None:
        """A capture hook wrote this chat folder's files."""
        by = request_profile.asked_by() if ultralog.enabled() else ""
        with self._changes_lock:
            self._changed_chats.add(Path(folder))
            self._told_by = by or self._told_by

    def note_watch_event(self, path: str | None, *, folder: str | None = None) -> None:
        """The watcher saw ``path`` change (None: nothing it can place;
        ``folder``: the path is a folder and this happened to it). A file in
        a chat folder names that chat. A source the stamp walk reads outside
        the chats (a CSV, a detail file) moves its area's stamp only, and a
        file outside projects/ that no build reads (the message ledger,
        write receipts) needs no walk at all; nor does a folder created
        outside projects/ (a new note's folder): its files come as their own
        events. Anything else — a folder moved or deleted, any folder or
        non-source file under projects/, a source whose area is the chats —
        makes the next build walk every file."""
        if folder is None and self.storage_sync is not None:
            self.storage_sync.note_event(path)
        chat = source = None
        other = False
        if folder is not None:
            parts = ()
            if path:
                try:
                    parts = Path(path).relative_to(self.data_root).parts
                except ValueError:
                    pass
            if folder == "created" and parts and parts[0] != chatstore.PROJECTS:
                other = True
            path = None
        if path is not None:
            try:
                parts = Path(path).relative_to(self.data_root).parts
            except ValueError:
                parts = ()
            if (len(parts) >= 5 and parts[0] == chatstore.PROJECTS and parts[2] == chatstore.CHATS
                    and not parts[3].startswith(chatstore.INCOMING)):
                chat = self.data_root.joinpath(*parts[:4])
            elif parts and self._stamped_source(parts):
                if self._area(Path(*parts)) != "chats":
                    source = self.data_root.joinpath(*parts)
            elif parts and parts[0] != chatstore.PROJECTS:
                other = True
        with self._changes_lock:
            if chat is not None:
                self._changed_chats.add(chat)
            elif source is not None:
                self._changed_sources.add(source)
            elif other:
                self._changed_other = True
            else:
                self._changes_unknown = True

    # The project files the stamp walk reads (ProjectFolder.discover).
    _PROJECT_SOURCES = ("goals.csv", "decisions.csv", "activity_log.csv", "log.md")

    @classmethod
    def _stamped_source(cls, rel: tuple[str, ...]) -> bool:
        """Is this path (below the data root) one _collect_stamps notes?
        The same places, in the same order; test_partial_walk checks that
        every file the walk notes answers yes."""
        name = rel[-1]
        if len(rel) == 1:
            return (name.endswith(".json") or name == "scans.csv" or name in FILE_SOURCES
                    or any(name == e.csv for e in ENTITIES.values()) or any(name == c for _, c, _ in LEDGERS))
        if rel[0] == "snapshots":
            return len(rel) == 2 and name.endswith(".md")
        if any(rel[0] == e.detail_dir for e in ENTITIES.values()):
            if len(rel) == 2:
                return name.endswith(".md")
            return (rel[0] == ENTITIES["note"].detail_dir and len(rel) == 3
                    and name.startswith("v") and name.endswith(".md"))
        if rel[0] == chatstore.PROJECTS:
            if len(rel) == 3:
                return name in cls._PROJECT_SOURCES
            if len(rel) == 4 and rel[2] == "architecture":
                return name.endswith(".md")
            if len(rel) == 4 and rel[2] in VERSIONED_KINDS:
                return name.startswith("v")
        return False

    def full_walk_due(self) -> bool:
        return time.monotonic() - self._last_full_walk >= self.FULL_WALK_EVERY_S

    def _take_changes(self) -> tuple[set[Path], set[Path], bool, bool]:
        """(chats, sources, other, unknown) noted since the last build."""
        with self._changes_lock:
            taken = (self._changed_chats, self._changed_sources, self._changed_other, self._changes_unknown)
            self._changed_chats, self._changed_sources = set(), set()
            self._changed_other = self._changes_unknown = False
            self._build_told_by, self._told_by = self._told_by, ""
        return taken

    def rebuild(self, *, partial_ok: bool = False) -> None:
        """Build again what changed, in staging tables, then swap them in.

        ``partial_ok``: the caller is the watcher, and the changes noted
        since the last build (note_watch_event, note_chat_changed) are all
        there is; when they are all chat files, only those chats are read.
        Every other caller (a writer reading back its own write) walks
        every file, as does any build that is not sure.

        One build runs at a time, on the caller's thread, and it never holds
        the read lock. A call that lands during a build asks for one more
        and returns once that one is in: a writer that rebuilds and reads
        back reads its own write, and a storm of file events costs two
        builds, not one each.

        Never raises: a file that cannot be loaded becomes a typed empty view
        and a ``load_errors`` entry, and a catastrophic failure keeps the
        previous views serving. The dashboard degrades; it does not die.
        """
        # A writer may have read the previous publication while validating
        # its change. Its subsequent reads must pin the result of rebuild.
        if (read := self._read_request()) is not None:
            read.reset()
        with self._build_cv:
            self._requested += 1
            want = self._requested
            if self._building:
                self._warm_wake.set()   # a build waits: a warm build resting ends its rest
            if not partial_ok:
                self._full_wanted = True
            if ultralog.enabled() and (self._asker is None or not (partial_ok or self._asker[0])):
                self._asker = (not partial_ok, request_profile.asked_by())
            if self._building:
                while self._completed < want:
                    self._build_cv.wait()
                return
            self._building = True
        try:
            while True:
                with self._build_cv:
                    target = self._requested
                    self._building_for = target
                    full, self._full_wanted = self._full_wanted, False
                    asker, self._asker = self._asker, None
                with self.source_files_lock:
                    self._next_build_full = full
                    self._next_build_asker = asker
                    self._build_once()
                with self._build_cv:
                    self._completed = target
                    self._build_done_at = time.monotonic()
                    if self._requested == target:
                        self._building = False
                    self._build_cv.notify_all()
                    if not self._building:
                        return
        except BaseException:
            with self._build_cv:
                self._building = False
                self._completed = self._requested
                self._build_cv.notify_all()
            raise

    @property
    def published_revision(self) -> int:
        """Grows with every publication: a write to the data that a table shows, or a rebuild that changed one."""
        return self._published.revision

    def chat_sizes(self) -> list[int] | None:
        """The size of each chat's ``chat.md`` as the build behind the published tables found it. None before the
        first one: nothing is walked for this."""
        signed = self._chats_sig
        return None if signed is None else [size for path, _, size in signed[0] if os.path.basename(path) == "chat.md"]

    def build_state(self) -> tuple[int, bool, float]:
        """Builds finished so far, whether one runs now, and when the last
        ended (``time.monotonic``): when the server may give memory back."""
        with self._build_cv:
            return self._completed, self._building, self._build_done_at

    def parsed_sessions(self) -> list[Any]:
        """The parsed sessions behind the published table, when complete.

        Readers can reuse their turn strings. After a disk load the parse
        cache can contain only the changed chats, so readers use the table
        until a full parsed layout is published.
        """
        layout = self._chat_layout or ()
        return [session for block in layout for session in block.parse[1]]

    def _build_once(self) -> None:
        full, self._next_build_full = self._next_build_full, True
        asker, self._next_build_asker = self._next_build_asker, None
        changed, sources, other, unknown = self._take_changes()
        self._partial = None
        self._partial_sources = set()
        # Nothing told is not «nothing changed»: a caller that noted nothing
        # (a test, a command sync run by hand) gets the full walk.
        reason = ("cold" if self._last_stamps is None else "caller_full" if full else "unknown_change" if unknown
                  else "full_walk_due" if self.full_walk_due() else "partial" if changed or sources or other
                  else "nothing_told")
        if reason == "partial":
            self._partial = changed
            self._partial_sources = sources
        try:
            recorder = ultralog.current_recorder()
            if recorder is None:
                self._walk_and_build()
            else:
                self._build_recorded(recorder, reason, asker, changed, sources)
        except Exception as exc:  # noqa: BLE001 — the store must survive anything
            with self._changes_lock:
                self._changes_unknown = True

            log.exception("rebuild failed — keeping previous views")
            with request_profile.view_lock(self._lock):
                self._published = replace(self._published, errors=[{
                    "file": str(self.data_root), "stage": "rebuild",
                    "error": f"{type(exc).__name__}: {exc}",
                }])

    def _walk_and_build(self) -> None:
        try:
            self._rebuild_inner()
        except _FullWalkNeeded:
            log.info("partial walk not enough — walking every file")
            self._partial = None
            self._note_build(reason="fallback_full")
            self._rebuild_inner()

    def _build_recorded(self, recorder: ultralog.Recorder, reason: str, asker: tuple[bool, str] | None,
                        changed: set[Path], sources: set[Path]) -> None:
        """The build as a work of the ultra-log. Its record says why every file was walked or not (``reason``),
        why the chat tables were made again, and how many files of each name moved. Names only of files the
        server names itself; no path, chat or title."""
        full, asked = asker or (False, "")
        # The watcher asks for whoever changed a chat, when that one said so.
        cause = asked if full or not self._build_told_by else self._build_told_by
        self._build_sources = Counter(path.name for path in sources)
        work = request_profile.Counts.begin("rebuild", ultralog.function_name(type(self)._build_once), recorder,
                                            cause=cause, reason=reason, chats_count=len(changed))
        self._build_work = work
        try:
            with request_profile.current_work(work):
                try:
                    self._walk_and_build()
                finally:
                    if reason != "cold":        # then every file is new
                        self._note_build(sources=self._known_sources())
        finally:
            self._build_work = None

    def _note_build(self, **facts: Any) -> None:
        if self._build_work is not None:
            self._build_work.note(**facts)

    def _known_sources(self) -> dict[str, int]:
        """The files behind this build by name: those it was told of, the chats' that moved, and the CSV of a
        table that was made again. A name that is not the server's own is only counted."""
        files = Counter(self._build_sources)
        for view, csv in [*((ent.view, ent.csv) for ent in ENTITIES.values()), *((view, csv) for view, csv, _ in LEDGERS), ("scans", "scans.csv")]:
            if view in self._built and csv not in files:
                files[csv] = 1
        known: Counter[str] = Counter()
        for name, count in files.items():
            known[name if name in KNOWN_FILES else "other"] += count
        return dict(sorted(known.items()))

    def _why_chat_tables(self, chats_sig: tuple) -> str:
        """Which condition of _build_views makes the chat tables again: all of them, whatever moved."""
        old = self._chats_sig
        if self._published.agents is None or "sessions" not in self._sigs:
            return "not_built"
        if self._rederive:
            return "parse_again"
        return "chats_changed" if old is None or chats_sig[0] != old[0] else "setting_changed"

    @staticmethod
    def _file_sig(paths: Iterable[Path]) -> tuple:
        """What a table is built from: each file's time, size and inode (an
        atomic rewrite is a new inode even in the same second at the same size)."""
        out = []
        for p in paths:
            try:
                st = p.stat()
                out.append((str(p), st.st_mtime_ns, st.st_size, st.st_ino))
            except OSError:
                out.append((str(p), None))
        return tuple(out)

    def _stage(self, con: duckdb.DuckDBPyConnection, name: str, sql: str, empty_sql: str,
               source: Path | None, errors: list[dict[str, str]]) -> None:
        """Build ``name`` as the table ``name__n``, from a view that is proved
        readable first — a bad file becomes an empty table and an error."""
        v = f"{name}__v"
        try:
            con.execute(f"CREATE OR REPLACE VIEW {v} AS {sql}")
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to register %s view: %s", name, exc)
            errors.append({"file": str(source) if source else name, "stage": "register",
                           "error": f"{type(exc).__name__}: {exc}"})
            con.execute(f"CREATE OR REPLACE VIEW {v} AS {empty_sql}")
        # Copying the view reads the file: a file that cannot be read fails
        # here, and the table is empty instead (the probe this replaces read
        # every file twice).
        try:
            con.execute(f"CREATE OR REPLACE TABLE {name}__n AS SELECT * FROM {v}")
        except Exception as exc:  # noqa: BLE001 — any reader failure counts
            errors.append({"file": str(source) if source else name, "stage": "view",
                           "error": f"{type(exc).__name__}: {exc}"})
            log.warning("view %s unreadable (%s) — degraded to empty", name, exc)
            con.execute(f"CREATE OR REPLACE TABLE {name}__n AS {empty_sql}")
        con.execute(f"DROP VIEW IF EXISTS {v}")

    @staticmethod
    def _no_file(sig: tuple) -> bool:
        """Whether a table's signature (_file_sig) names no file that exists.
        An empty or damaged file exists: it takes _stage, with its errors."""
        return all(entry[1] is None for entry in sig)

    @staticmethod
    def _stage_batch(con: duckdb.DuckDBPyConnection, selects: dict[str, str]) -> None:
        """Build each ``name`` as ``name__n`` from its SELECT, all in one call
        and one transaction. For sources known to read: nothing is probed and
        an error fails the batch."""
        if not selects:
            return
        con.execute("BEGIN TRANSACTION")
        try:
            con.execute(";\n".join(f'CREATE OR REPLACE TABLE "{name}__n" AS {sql}' for name, sql in selects.items()))
            con.execute("COMMIT")
        except BaseException:
            try:
                con.execute("ROLLBACK")
            except Exception:
                log.exception("table batch: rollback failed")
            raise

    def _commit_publication(
        self, publication: _Publication, swaps: dict[str, str], *, aliases: bool = False,
        task_row: tuple[str | None, ...] | None = None,
    ) -> None:
        """Commit the catalog and its revision while holding the publication lock."""
        self._con.execute("BEGIN TRANSACTION")
        try:
            if task_row is not None:
                ent = ENTITIES["task"]
                values = ", ".join(f"TRY_CAST(? AS {ent.sql_type(col)})" for col in ent.view_columns)
                self._con.execute(f"INSERT INTO {ent.view} VALUES ({values})", task_row)
            for name, staged in swaps.items():
                self._con.execute(f"DROP TABLE IF EXISTS {name}")
                self._con.execute(f"ALTER TABLE {staged} RENAME TO {name}")
            if aliases:
                self._con.execute("CREATE OR REPLACE VIEW scans_mutual AS SELECT * FROM scans")
                self._con.execute(_TIME_BLOCKS_SQL)
            self._con.execute("UPDATE _sp_publication SET revision = ?", (publication.revision,))
            # Readers can see COMMIT before it returns to Python.
            self._publishing = publication
            self._con.execute("COMMIT")
            self._published = publication
        except BaseException:
            try:
                self._con.execute("ROLLBACK")
            except Exception:
                log.exception("view swap: rollback failed")
            raise
        finally:
            self._publishing = None

    @staticmethod
    def _restage_in_place(con: duckdb.DuckDBPyConnection, stage: str, sql: str) -> bool:
        """Refill a task table's staging table kept from the last write, by
        rows (DELETE + INSERT), not by a new table: a catalog change waits
        for a build's own (its 11 chat tables) and made a task create take
        0.5–1.6 s during builds. False when there is none yet,
        its columns differ, or the file cannot be read: the caller stages a
        new table as before, with its errors."""
        try:
            if _shape(con, stage) != _shape(con, f"({sql})"):
                return False
        except Exception:  # noqa: BLE001 — no staging table yet, or a header that does not read
            return False
        try:
            con.execute("BEGIN TRANSACTION")
            con.execute(f"DELETE FROM {stage}")
            con.execute(f"INSERT INTO {stage} SELECT * FROM ({sql})")
            con.execute("COMMIT")
        except Exception:  # noqa: BLE001 — the file did not read: the old path records why
            try:
                con.execute("ROLLBACK")
            except Exception:  # noqa: BLE001
                pass
            return False
        return True

    def _commit_in_place(self, publication: _Publication, staged: dict[str, str]) -> None:
        """_commit_publication for task tables whose staging table has their
        columns: the rows are replaced in one transaction (DELETE + INSERT),
        no table is dropped or renamed, so it does not wait for a build's
        catalog changes. A reader sees the old rows or the new, never none."""
        self._con.execute("BEGIN TRANSACTION")
        try:
            for name, stage in staged.items():
                self._con.execute(f"DELETE FROM {name}")
                self._con.execute(f"INSERT INTO {name} SELECT * FROM {stage}")
            self._con.execute("UPDATE _sp_publication SET revision = ?", (publication.revision,))
            self._publishing = publication
            self._con.execute("COMMIT")
            self._published = publication
        except BaseException:
            try:
                self._con.execute("ROLLBACK")
            except Exception:
                log.exception("task swap in place: rollback failed")
            raise
        finally:
            self._publishing = None

    def _ledger_sql(self, path: Path, cols: tuple[str, ...]) -> tuple[str, str]:
        empty = (
            "SELECT " + ", ".join(f"CAST(NULL AS VARCHAR) AS {_q(c)}" for c in cols) + " WHERE FALSE"
        )
        present = set(_read_csv_header(path)) if path.exists() else set()
        if not present:
            return empty, empty
        body = (
            "SELECT " + ", ".join(_q(c) if c in present else f"CAST(NULL AS VARCHAR) AS {_q(c)}" for c in cols)
            + " " + _from_clause(path)
        )
        return body, empty

    def task_source_version(self) -> tuple:
        return self._file_sig((self.data_root / ENTITIES["task"].csv,))

    def task_append_prefix(self) -> tuple[tuple, bytes] | None:
        """Read a stable copy of the published prefix under the CSV writer lock.

        An external editor can overwrite existing bytes without taking that
        lock. The append masks its mtime, so the bytes must still match later.
        Bound the temporary memory and let larger ledgers use the usual scan.
        """
        ent = ENTITIES["task"]
        before = self.task_source_version()
        if before != self._sigs.get(ent.view) or len(before[0]) != 4 or not 0 < before[0][2] <= 4 * 1024**2:
            return None
        try:
            with (self.data_root / ent.csv).open("rb") as source:
                prefix = source.read(before[0][2] + 1)
        except OSError:
            return None
        if len(prefix) != before[0][2] or self.task_source_version() != before:
            return None
        return before, prefix

    @request_profile.staged
    def rebuild_tasks(self, appended: TaskAppend | None = None) -> None:
        """Publish the durable task files without joining the transcript rebuild."""
        if (read := self._read_request()) is not None:
            read.reset()
        ent = ENTITIES["task"]
        sources = {name: self.data_root / csv for name, csv in _TASK_SOURCES.items()}
        with self.task_sources_lock:
            con = self._reader.cursor()
            try:
                while not self._publish_task_files(con, sources, ent, appended):
                    pass  # A concurrent file write moved the source while it was reading.
            finally:
                con.close()

    def _publish_task_files(
        self, con: duckdb.DuckDBPyConnection, sources: dict[str, Path], ent: Entity, appended: TaskAppend | None = None,
    ) -> bool:
        signatures = {name: self._file_sig((path,)) for name, path in sources.items()}
        changed = {name for name, sig in signatures.items() if sig != self._sigs.get(name)}
        task_row = None
        if (appended is not None and changed == {ent.view} and self._sigs.get(ent.view) == appended.before
                and not self._view_errors.get(ent.view)
                and appended.matches(sources[ent.view], signatures[ent.view])):
            task_row = tuple(None if (v := appended.row.get(c)) is None or v == "" else str(v)
                             for c in ent.view_columns)
        staged = {name: f"{name}__task__n" for name in changed if task_row is None}
        errors: dict[str, list[dict[str, str]]] = {name: [] for name in changed}
        done = False
        try:
            if ent.view in staged:
                path = sources[ent.view]
                empty = _empty_entity_sql(ent)
                sql = _entity_select(ent, path) if path.exists() else None
                if not self._restage_in_place(con, staged[ent.view], sql or empty):
                    self._stage(con, f"{ent.view}__task", sql or empty, empty, path, errors[ent.view])
            for name, _, cols in _TASK_LEDGERS:
                if name in changed:
                    path = sources[name]
                    sql, empty = self._ledger_sql(path, cols)
                    if not self._restage_in_place(con, staged[name], sql):
                        self._stage(con, f"{name}__task", sql, empty, path, errors[name])
            with request_profile.view_lock(self._lock):
                if any(self._file_sig((path,)) != signatures[name] for name, path in sources.items()):
                    return False
                old = self._published
                # A document-only edit can also change the task answer.
                stamp = max(time.time(), old.stamps.get("tasks", 0.0) + 1e-6)
                replaced_files = {str(sources[name]) for name in changed}
                publication = replace(
                    old, revision=old.revision + 1, mtime=max(old.mtime + 1e-6, stamp),
                    stamps={**old.stamps, "tasks": stamp},
                    errors=[error for error in old.errors if error["file"] not in replaced_files]
                    + [error for group in errors.values() for error in group],
                )
                kept = False
                if task_row is not None:
                    if appended is None or self._sigs.get(ent.view) != appended.before:
                        return False
                    self._commit_publication(publication, staged, task_row=task_row)
                elif staged and all(_shape(con, live) == _shape(con, stage) for live, stage in staged.items()):
                    self._commit_in_place(publication, staged)
                    kept = True
                else:
                    self._commit_publication(publication, staged)
                self._sigs.update({name: signatures[name] for name in changed})
                self._view_errors.update(errors)
                if not kept:
                    staged.clear()
                done = True
            return True
        finally:
            # A staging table that was copied in place stays for the next
            # write (its refill is no catalog change); one renamed into
            # place is gone; one of a write that did not publish is dropped.
            if not done:
                for name in staged.values():
                    con.execute(f"DROP TABLE IF EXISTS {name}")

    def _rebuild_inner(self) -> None:
        t0 = time.perf_counter()
        partial = self._partial
        if partial is None:
            self._last_full_walk = time.monotonic()
        con = self._con.cursor()
        self._built = {}
        self._built_errors = {}
        try:
            errors, projects, agents, chats_sig, collected, stamps = self._build_views(con)
        finally:
            con.close()

        with request_profile.view_lock(self._lock):
            # An independent task publication can overtake transcript parsing.
            # A staged task file is safe to install only if its signature is
            # still the source's current signature.
            swaps = dict.fromkeys(self._built)
            for name, source in _TASK_SOURCES.items():
                path = self.data_root / source
                if name in swaps and name in self._sigs and self._built[name] != self._file_sig((path,)):
                    del swaps[name]
                if name not in swaps:
                    # The planned errors can predate a task-only publication,
                    # even when this rebuild staged no task table at all.
                    current = self._view_errors.get(name, [])
                    if [error for error in errors if error["file"] == str(path)] != current:
                        errors = [error for error in errors if error["file"] != str(path)] + current
            self._note_build(tables_count=len(swaps))
            publication = self._next_publication(errors, projects, agents, chats_sig, collected, stamps)
            # The rebuild request still completes and wakes its waiters. An
            # unchanged catalog needs neither new aliases nor a new revision.
            if not swaps and replace(publication, revision=self._published.revision) == self._published:
                return
            self._commit_publication(publication, {name: f"{name}__n" for name in swaps}, aliases=bool(swaps))
            if "sessions" in swaps:
                # The per-chat tables now published are the ones just staged.
                self._chat_layout = self._staged_layout
            self._sigs.update({name: sig for name, sig in self._built.items() if sig is not None and name in swaps})
            self._view_errors.update({name: self._built_errors[name] for name in swaps})
            self._chats_sig = chats_sig
        if self.disk_catalogue is not None:
            self.disk_catalogue.wake()
        if errors:
            log.warning("rebuild degraded: %d source(s) unreadable", len(errors))
        ms = int((time.perf_counter() - t0) * 1000)
        log.log(
            logging.WARNING if ms >= SLOW_REBUILD_MS else logging.INFO,
            "views rebuilt: projects=%d tables=%d view_mtime=%.3f", len(projects), len(swaps), publication.mtime,
            extra={"ms": ms, "walk": "full" if partial is None else "partial",
                   **({"why": "slow rebuild"} if ms >= SLOW_REBUILD_MS else {})},
        )

    def _next_publication(
        self, errors: list[dict[str, str]], projects: list[ProjectFolder],
        agents: list[dict[str, Any]] | None, chats_sig: tuple | None,
        collected: float, stamps: dict[str, float],
    ) -> _Publication:
        # Move an ETag when data changes without a greater file mtime
        # (restores and settings changes), and keep it on a no-op rebuild.
        old = self._published
        rederived = chats_sig != self._chats_sig
        rebuilt = self._built_areas
        fresh = collected or (0.0 if old.mtime else time.time())
        mtime = max(fresh, old.mtime)
        if fresh <= old.mtime and (rederived or rebuilt or not old.mtime):
            mtime += 1e-6
        next_stamps = {}
        for area, stamp in stamps.items():
            previous = old.stamps.get(area, 0.0)
            if stamp > previous:
                next_stamps[area] = stamp
            elif area in rebuilt or (area == "chats" and rederived):
                next_stamps[area] = previous + 1e-6
            else:
                next_stamps[area] = previous
        return _Publication(old.revision + 1, mtime, next_stamps, projects, agents, errors)

    def _build_views(self, con: duckdb.DuckDBPyConnection) -> tuple[
        list[dict[str, str]], list[ProjectFolder], list[dict[str, Any]] | None,
        tuple | None, float, dict[str, float],
    ]:
        """Every view and derived table on ``con``, which nobody reads yet."""
        errors: list[dict[str, str]] = []
        partial = self._partial
        projects = self._discover_projects()
        if partial is not None and any(p.closed for p in projects + self._published.projects) and (
                {p.code for p in projects if p.closed} != {p.code for p in self._published.projects if p.closed}):
            raise _FullWalkNeeded()   # the chats of a whole project came or went, and no event told of them
        # The mtime snapshot is taken before any table is staged, not after:
        # a write landing while a table is built must bump the next build's
        # stamp, not be folded into this one's while the table predates it
        # (the next build would then rebuild the table and move no stamp,
        # and every ETag would say 304 over new rows).
        stamps = self._collect_stamps(projects) if partial is None else self._collect_chat_stamps(partial)
        self._last_stamps = dict(stamps)
        collected = max(stamps.values(), default=0.0)
        self._built_areas = set()
        # Tables with no file behind them: their empty SELECTs, staged in one
        # batch below (a new data folder has about 60 of them).
        no_file: dict[str, str] = {}

        # One canonical view per registered entity. Each view unions the
        # mutual CSV at data_root with any per-project overlay CSVs
        # (goals/decisions/activity also live under projects/<code>/),
        # every source normalised to the entity's canonical schema.
        for ent in ENTITIES.values():
            mutual = self._mutual_csv_path(ent)
            sig = self._entity_sig(ent, projects)
            if self._sigs.get(ent.view) == sig:
                errors.extend(self._view_errors.get(ent.view, []))
                continue
            view_errors: list[dict[str, str]] = []
            errors_all, errors = errors, view_errors
            parts: list[str] = []
            sources: list[Path] = []
            if mutual.exists():
                try:
                    sql = _entity_select(ent, mutual)
                except Exception as exc:  # noqa: BLE001
                    sql = None
                    errors.append({"file": str(mutual), "stage": "header",
                                   "error": f"{type(exc).__name__}: {exc}"})
                if sql:
                    parts.append(sql)
                    sources.append(mutual)
                elif mutual.stat().st_size > 0:
                    # The file exists and holds bytes, yet no header could
                    # be read — that is corruption, not emptiness.
                    errors.append({"file": str(mutual), "stage": "header",
                                   "error": "no readable header row"})
            if ent.project_overlay:
                for pf in projects:
                    src = getattr(pf, ent.project_overlay)
                    if src is not None:
                        try:
                            sql = _entity_select(ent, src, project_code=pf.code)
                        except Exception as exc:  # noqa: BLE001
                            sql = None
                            errors.append({"file": str(src), "stage": "header",
                                           "error": f"{type(exc).__name__}: {exc}"})
                        if sql:
                            parts.append(sql)
                            sources.append(src)
                        elif src.stat().st_size > 0:
                            errors.append({"file": str(src), "stage": "header",
                                           "error": "no readable header row"})
            body = (
                "\n    UNION ALL\n".join(parts)
                if parts
                else _empty_entity_sql(ent)
            )
            if ent.name == "goal":
                # children_n is derived from actual child rows so the
                # count is always truthful, whatever the CSV column says.
                body = _wrap_goal_children(ent, body)
            if not parts and self._no_file(sig):
                no_file[ent.view] = body
            else:
                self._stage(con, ent.view, body, _empty_entity_sql(ent), sources[0] if sources else None, errors)
            errors = errors_all
            errors.extend(view_errors)
            self._built[ent.view], self._built_errors[ent.view] = sig, view_errors
            self._built_areas.add(self._area(Path(ent.csv)))

        # Ledgers — append-only CSVs that are not full Entities (no MD
        # detail, no generic create) but need the same typed-empty view.
        for view_name, csv_name, cols in LEDGERS:
            ledger_csv = self.data_root / csv_name
            sig = self._ledger_sig(csv_name)
            if self._sigs.get(view_name) == sig:
                errors.extend(self._view_errors.get(view_name, []))
                continue
            full_sql, empty_sql = self._ledger_sql(ledger_csv, cols)
            view_errors = []
            if full_sql == empty_sql and self._no_file(sig):
                no_file[view_name] = empty_sql
            else:
                self._stage(con, view_name, full_sql, empty_sql, ledger_csv, view_errors)
            errors.extend(view_errors)
            self._built[view_name], self._built_errors[view_name] = sig, view_errors
            self._built_areas.add(self._area(Path(csv_name)))

        # scans view — one CSV that all projects/agents append to.
        scans_csv = self._scans_csv()
        sig = self._file_sig([scans_csv])
        if self._sigs.get("scans") == sig:
            errors.extend(self._view_errors.get("scans", []))
        else:
            empty_sql = _empty_scans_sql()
            scans_sql = _SCANS_SELECT.format(path=_sql_escape(str(scans_csv))) if scans_csv.exists() else empty_sql
            view_errors = []
            if scans_sql == empty_sql and self._no_file(sig):
                no_file["scans"] = empty_sql
            else:
                self._stage(con, "scans", scans_sql, empty_sql, scans_csv, view_errors)
            errors.extend(view_errors)
            self._built["scans"], self._built_errors["scans"] = sig, view_errors
            self._built_areas.add("scans")
        # (scans_mutual, the alias call sites use, is a view made at the swap.)
        self._stage_batch(con, no_file)

        # agents + sessions: parsed only when the transcripts themselves
        # moved. Everything above is a view over CSVs and costs
        # milliseconds; the parse reads every chat log, so it runs on its
        # own signal and its rows are kept for the builds in between.
        walked = self._sig_entries
        chats_sig = self._chats_signature(projects, partial)
        agents = self._published.agents
        old_sig = self._chats_sig
        why = ""
        if self._build_work is not None:
            now = self._sig_entries
            self._build_sources.update((now.get(key) or walked[key])[0][2] for key in now.keys() | walked.keys()
                                       if now.get(key) != walked.get(key))
            why = self._why_chat_tables(chats_sig)
        derived = None
        if chats_sig != old_sig or agents is None or "sessions" not in self._sigs or self._rederive:
            if partial is not None and (agents is None or self._rederive):
                raise _FullWalkNeeded()
            try:
                agents = (self._reload_agents(agents, partial) if partial is not None and agents is not None
                          else self._load_agents(projects))
                with request_profile.stage(self._derive):
                    derived = self._derive(agents)
                self._rederive = False
            except _FullWalkNeeded:
                raise
            except Exception as exc:  # noqa: BLE001 — chat logs are foreign input
                errors.append({"file": "chats", "stage": "sessions",
                               "error": f"{type(exc).__name__}: {exc}"})
                log.exception("session derivation failed — keeping previous sessions")
                chats_sig = old_sig
        # The session tables are written again only from new derived rows.
        if derived is not None or "sessions" not in self._sigs:
            with request_profile.stage(self._materialize_sessions):
                self._materialize_sessions(con, derived)
            self._note_build(chat_tables_reason=why)
            for table in self._DERIVED_TABLES:
                self._built[table], self._built_errors[table] = ("derived", chats_sig), []
            self._built_areas.add("chats")
        return errors, projects, agents, chats_sig, collected, stamps

    def _entity_sig(self, ent: Entity, projects: Iterable[ProjectFolder]) -> tuple:
        """What an entity's table is built from: its mutual CSV and the
        projects' overlays."""
        overlays = [getattr(pf, ent.project_overlay) for pf in projects] if ent.project_overlay else []
        return self._file_sig([self._mutual_csv_path(ent), *[o for o in overlays if o is not None]])

    def _ledger_sig(self, csv_name: str) -> tuple:
        return self._file_sig([self.data_root / csv_name])

    def source_sigs(self, projects: list[ProjectFolder]) -> tuple[dict[str, tuple], tuple]:
        """Each table's signature as a build would record it now, without
        building anything (stats only): by table name, and the chats
        signature. Equal to ``_sigs`` after a full build over the same files
        (the disk catalogue's start check compares the two)."""
        chats_sig = self._chats_signature(projects)
        sigs: dict[str, tuple] = {ent.view: self._entity_sig(ent, projects) for ent in ENTITIES.values()}
        sigs.update({view: self._ledger_sig(csv) for view, csv, _cols in LEDGERS})
        sigs["scans"] = self._file_sig([self._scans_csv()])
        sigs.update({table: ("derived", chats_sig) for table in self._DERIVED_TABLES})
        return sigs, chats_sig

    def publish_loaded(
        self, files: dict[str, Path], sigs: dict[str, tuple], chats_sig: tuple,
        projects: list[ProjectFolder], agents: list[dict[str, Any]], stamps: dict[str, float],
        errors: list[dict[str, str]], view_errors: dict[str, list[dict[str, str]]],
    ) -> None:
        """Publish a catalogue read from Parquet files (disk_catalogue.load)
        as the first publication, in place of a first build: the files were
        checked unchanged since it was written. Only before any build."""
        con = self._con.cursor()
        try:
            self._stage_batch(con, {name: f"SELECT * FROM read_parquet('{_sql_escape(str(path))}')"
                                    for name, path in files.items()})
        finally:
            con.close()
        collected = max(stamps.values(), default=0.0)
        with request_profile.view_lock(self._lock):
            publication = _Publication(self._published.revision + 1, collected or time.time(), dict(stamps),
                                       projects, agents, errors)
            self._commit_publication(publication, {name: f"{name}__n" for name in files}, aliases=True)
            self._sigs = dict(sigs)
            self._view_errors = {name: list(view_errors.get(name, [])) for name in files}
            self._chats_sig = chats_sig
            self._chat_layout = None
            self._last_stamps = dict(stamps)
        with self._build_cv:
            self._requested += 1
            self._completed = self._requested
            self._build_done_at = time.monotonic()
            self._build_cv.notify_all()

    def chat_entries(self) -> dict[str, list[Any]] | None:
        """Each signed chat file behind the published chat tables — {key:
        [project, agent, file name, path, mtime, size]} — or None when the
        last walk's entries are not the ones the published tables were built
        from (a build under way). Read under the view lock (the disk
        catalogue writes it beside each version)."""
        entries = dict(self._sig_entries)
        published = self._chats_sig
        if published is None:
            return None
        if (tuple(entry for _, entry in sorted(entries.values())), published[1]) != published:
            return None
        return {key: [*meta, *entry] for key, (meta, entry) in entries.items()}

    def splice_chats(self, folders: set[Path]) -> int:
        """After a load from disk whose version predates these chats' files:
        parse only them and replace their rows in the chat tables, in one
        transaction (each row of those tables belongs to one chat). Their new
        prompt prints are clustered among themselves only, until the warm
        build clusters every print again. Returns the chats spliced; raises
        when a folder has no chat in the agents list (a new chat: the caller
        builds in full)."""
        agents = self._published.agents or []
        subset = [a for a in agents
                  if (p := given_path(a.get("_chat_path"))) is not None and p.parent in folders]
        found = {given_path(a.get("_chat_path")).parent for a in subset}  # type: ignore[union-attr]
        if found != folders:
            raise ValueError(f"{len(folders - found)} moved chat folder(s) have no chat")
        derived = self._derive(subset)
        self._turn_clusters = None      # the subset's clusters are not the whole one
        ids = sorted({str(a.get("agent_id") or "") for a in subset})
        con = self._con.cursor()
        try:
            self._chat_layout = None
            self._materialize_sessions(con, derived)
            with request_profile.view_lock(self._lock):
                publication = replace(self._published, revision=self._published.revision + 1)
                marks = ", ".join("?" for _ in ids)
                self._con.execute("BEGIN TRANSACTION")
                try:
                    # The labels of these chats' prints before: a print the
                    # version held keeps its group (the subset's own
                    # clustering knows only the moved chats).
                    self._con.execute(
                        "CREATE OR REPLACE TEMP TABLE _sp_splice_old AS SELECT agent_id, at_ts, print, cluster "
                        f"FROM turn_prints WHERE agent_id IN ({marks})", ids)
                    for table in self._DERIVED_TABLES:
                        self._con.execute(f"DELETE FROM {table} WHERE agent_id IN ({marks})", ids)
                        self._con.execute(f"INSERT INTO {table} SELECT * FROM {table}__n")
                    self._con.execute(
                        "UPDATE turn_prints AS t SET cluster = o.cluster FROM _sp_splice_old AS o "
                        "WHERE t.agent_id = o.agent_id AND t.at_ts = o.at_ts AND t.print = o.print")
                    # A new print the same as one elsewhere joins that one's group.
                    self._con.execute(
                        "UPDATE turn_prints AS t SET cluster = e.cluster FROM "
                        f"(SELECT print, min(cluster) AS cluster FROM turn_prints WHERE agent_id NOT IN ({marks}) "
                        "AND cluster <> '' GROUP BY print) AS e "
                        f"WHERE t.print = e.print AND t.agent_id IN ({marks}) AND NOT EXISTS "
                        "(SELECT 1 FROM _sp_splice_old o WHERE o.agent_id = t.agent_id AND o.at_ts = t.at_ts "
                        "AND o.print = t.print)", [*ids, *ids])
                    self._con.execute("DROP TABLE _sp_splice_old")
                    self._con.execute("UPDATE _sp_publication SET revision = ?", (publication.revision,))
                    self._publishing = publication
                    self._con.execute("COMMIT")
                    self._published = publication
                except BaseException:
                    self._con.execute("ROLLBACK")
                    raise
                finally:
                    self._publishing = None
        finally:
            for table in self._DERIVED_TABLES:
                con.execute(f"DROP TABLE IF EXISTS {table}__n")
            con.close()
            self._chat_layout = None
            self._staged_layout = None
        return len(subset)

    def warm(self) -> None:
        """After a load from disk: parse every chat once, as a full build
        does, so later builds read only what moved; its tables equal the
        loaded ones over the same files.

        Gently: it parses beside the server's requests in one interpreter,
        and its pure-Python parse held the interpreter lock long enough to
        make pages ~4x slower for ~35 s after a start (8 Dec, his data). So
        the interpreter hands over more often while it runs
        (WARM_SWITCH_INTERVAL_S), and it rests after each chat as long as
        that chat's parse took (WARM_REST_RATIO). It takes longer; nothing
        waits for it."""
        self._rederive = True
        self._gentle = True
        self._warm_wake.clear()
        _gentle_enter()
        try:
            self.rebuild()
        finally:
            self._gentle = False
            _gentle_leave()

    def _rest(self, seconds: float) -> None:
        """The warm build's rest after a chat; a build asked for meanwhile
        ends it at once (rebuild() sets _warm_wake)."""
        self._warm_wake.wait(seconds)

    def _derive(self, agents: list[dict[str, Any]]) -> dict[str, Any]:
        """Everything the chat logs say, parsed once: ``_blocks`` (each chat
        with its parse and the turn its commands act from), ``_groups`` (each
        turn print's cluster) and the rows of the tables written whole. Pure
        Python and no connection, so it runs off the lock. A changed chat signature replaces the tables;
        unchanged builds reuse the materialized tables."""
        from . import app_settings
        from . import turntimes
        from .sessions import TurnClusters, cluster_labels, derive_sessions, first_operator_turn
        from .skilllib import read_uses

        gap = int(app_settings.load(self.data_root).get("sessions.gap_minutes", 30))
        partial = self._partial
        # A chat imported from a tool's own log afterwards (sessionimport.py)
        # is read, never acted on: a #done or #vision in an old message must
        # not close a task or keep a vision weeks later.
        # A helper chat (a codex exec, a claude -p another chat started) the
        # same: its messages were written by an agent, and a command in them
        # is no operator's (hookshared.HELPER_KINDS).
        # A resumed imported chat acts from its first live turn on
        # (``live_from``, capture.py open_turn): the gate is per turn, not
        # per chat. ``muted`` maps a chat to the first turn that acts.
        muted: dict[str, float] = {}
        for a in agents:
            if first := first_operator_turn(a):
                muted[str(a.get("agent_id") or "")] = first

        chats = []
        for a in agents:
            chat_path = given_path(a.get("_chat_path"))
            # A partial walk trusts the last build for the chats it was not
            # told about: no stat of their files (_build_once).
            if chat_path is not None and ((partial is not None and chat_path.parent not in partial
                                           and str(chat_path) in self._chat_cache) or os.path.exists(chat_path)):
                chats.append(
                    (str(a.get("project") or ""), str(a.get("agent_id") or ""), chat_path)
                )
        # One chat is parsed again only when its file moved. A new turn in
        # one chat used to re-read all forty-six.
        kept: dict[str, tuple[tuple, list]] = {}
        blocks: list[tuple[str, tuple, float]] = []
        rows = []
        for project, agent_id, chat_path in chats:
            key = str(chat_path)
            hit = self._chat_cache.get(key)
            if (partial is not None and chat_path.parent not in partial and hit is not None
                    and hit[0][2:5] == (gap, project, agent_id)):
                kept[key] = hit
                blocks.append((key, hit, muted.get(agent_id, 0)))
                rows.extend(hit[1])
                continue
            try:
                st = chat_path.stat()
            except OSError:
                continue
            # The turn times beside the chat change a session's numbers too.
            sig = (st.st_mtime_ns, st.st_size, gap, project, agent_id, turntimes.signature(chat_path.parent))
            hit = self._chat_cache.get(key)
            if hit is None or hit[0] != sig:
                parsed_at = time.perf_counter()
                hit = (sig, derive_sessions([(project, agent_id, chat_path)], gap_minutes=gap,
                                            built=self._built_chats.setdefault(key, {})))
                if self._gentle and self._requested == self._building_for:
                    # The warm build gives the interpreter back to the
                    # requests after each chat — only while no build waits
                    # behind it (a turn must not wait for its rests).
                    self._rest(min(WARM_REST_MAX_S, (time.perf_counter() - parsed_at) * WARM_REST_RATIO))
            kept[key] = hit
            blocks.append((key, hit, muted.get(agent_id, 0)))
            rows.extend(hit[1])
        self._chat_cache = kept
        self._built_chats = {key: built for key, built in self._built_chats.items() if key in kept}

        # Near-duplicate clustering, once, across every project's log. A
        # prompt is re-sent with a line changed far more often than byte
        # for byte, so "how many times did I send this" is a question
        # about the cluster, never about the fingerprint.
        prints = [p for r in rows for p in r.turn_prints]
        for p in prints:
            p["key"] = f"{p['project']}|{p['agent_id']}|{p['session_id']}|{p['turn']}"
        signatures = [(p["key"], p["shingles"], p["words"]) for p in prints if p["shingles"]]
        # While the chats only gain turns, the clusters of the last build
        # take the new prints (TurnClusters): the same partition a run over
        # every print makes. A print gone or changed starts them again.
        current = {k: (sh, w) for k, sh, w in signatures}
        kept_clusters = self._turn_clusters
        if (kept_clusters is None or len(current) != len(signatures)
                or any(current.get(k) != v for k, v in kept_clusters.by_key.items())):
            kept_clusters = TurnClusters()
            kept_clusters.add(signatures)
        else:
            kept_clusters.add([s for s in signatures if s[0] not in kept_clusters.by_key])
        self._turn_clusters = kept_clusters
        # The label the pages know a cluster by: stable while it grows.
        groups = cluster_labels(kept_clusters.result(), prints)
        return {
            # The per-chat tables come as blocks: _materialize_sessions makes
            # the rows of a chat that changed and copies the others' (_chat_rows).
            "_blocks": blocks,
            "_groups": groups,
            "skill_uses": self._skill_uses(chats, kept, read_uses, partial),
        }

    def _skill_uses(self, chats: list[tuple[str, str, Path]], kept: dict[str, tuple[tuple, list]],
                    read_uses: Any, partial: set[Path] | None) -> list[tuple]:
        """skill_uses rows, chat by chat in _derive's order: read_uses for a
        chat whose skills.jsonl or sessions changed, the kept rows for the
        others (a partial walk does not even stat theirs)."""
        cache: dict[str, tuple[Any, Any, list[tuple]]] = {}
        out: list[tuple] = []
        for project, agent_id, chat_path in chats:
            key = str(chat_path)
            hit = kept.get(key)
            sessions = hit[1] if hit is not None else []
            old = self._uses_cache.get(key)
            if partial is not None and chat_path.parent not in partial and old is not None and old[1] is sessions:
                cache[key] = old
                out.extend(old[2])
                continue
            try:
                st = (chat_path.parent / "skills.jsonl").stat()
                stamp: Any = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                stamp = None
            if old is not None and old[0] == stamp and old[1] is sessions:
                cache[key] = old
            else:
                cache[key] = (stamp, sessions, [tuple(u) for u in read_uses([(project, agent_id, chat_path)], sessions)])
            out.extend(cache[key][2])
        self._uses_cache = cache
        return out

    @staticmethod
    def _chat_rows(table: str, sessions: list[Any], acts_from: float, groups: tuple[str, ...] = ()) -> list[tuple]:
        """One chat's rows of a per-chat table, in _derive's order. A command
        in a turn before ``acts_from`` is read, never acted on (_derive);
        ``groups`` is the cluster of each of its turn prints, in order."""
        def acts(k: dict[str, Any]) -> bool:
            return int(k.get("turn") or 0) >= acts_from
        if table == "sessions":
            return [
                (r.id, r.project, r.agent_id, r.created_date, r.start_time, r.end_time,
                 r.duration_min, r.turns_n, r.l1, json.dumps(r.turns, ensure_ascii=False),
                 r.chat_start_line, r.chat_end_line, r.agent_min, r.waiting_min, r.timed, r.helper_min)
                for r in sessions
            ]
        if table == "task_mentions":
            return [
                (m["task_id"], m["project"], m["agent_id"], m["session_id"], m["turn"],
                 m["at"], m["role"], m["excerpt"], int(m.get("task_turn") or 0))
                for r in sessions for m in r.mentions
            ]
        if table == "prompt_marks":
            return [
                (m["project"], m["agent_id"], m["session_id"], m["turn"], m["at"],
                 m["title"], m["body"], m["print"])
                for r in sessions for m in r.prompt_marks if acts(m)
            ]
        if table == "keep_marks":
            return [
                (k["kind"], k["project"], k["agent_id"], k["session_id"], k["turn"],
                 k["at"], k["title"], k["body"])
                for r in sessions for k in r.keep_marks if acts(k)
            ]
        if table == "important_tags":
            return [
                (k["kind"], k["project"], k["agent_id"], k["session_id"], k["turn"],
                 k["at"], k["excerpt"], k["tasks"])
                for r in sessions for k in r.important_tags if acts(k)
            ]
        if table == "done_tags":
            return [
                (k["project"], k["agent_id"], k["session_id"], k["turn"], k["at"],
                 k["excerpt"], k["tasks"], k["direct_tasks"])
                for r in sessions for k in r.done_tags if acts(k)
            ]
        if table == "now_tags":
            return [
                (k["project"], k["agent_id"], k["session_id"], k["turn"], k["at"],
                 k["column_"], k["lane"], k["answered"], k["body"])
                for r in sessions for k in r.now_tags if acts(k)
            ]
        if table == "think_tags":
            return [
                (k["kind"], k["project"], k["agent_id"], k["session_id"], k["turn"], k["at"],
                 k["tasks"], k["creates"], k["capture_order"])
                for r in sessions for k in r.think_tags if acts(k)
            ]
        if table == "easy_tags":
            return [
                (k["agent_id"], k["session_id"], k["turn"], k["at"], k["marked"], k["tasks"], k["capture_order"])
                for r in sessions for k in r.easy_tags if acts(k)
            ]
        if table == "turn_prints":
            prints = [p for r in sessions for p in r.turn_prints]
            return [
                (p["print"], p["project"], p["agent_id"], p["session_id"], p["turn"],
                 p["at"], p["words"], p["head"], group, p["body"])
                for p, group in zip(prints, groups, strict=True)
            ]
        raise KeyError(table)

    # The tables derived from the chat logs, in the column order _derive
    # writes them. Real tables, not views over files: the source is
    # Python-parsed chat.md content.
    #
    # sessions      — the work sessions, each with its turns as JSON.
    # task_mentions — every task id seen in a captured turn, by role; a
    #                 task's chat history is one query away, no ledger.
    # prompt_marks  — turns the operator tagged #prompt; turn_prints — a
    #                 fingerprint of every user turn, which is how the
    #                 prompt library counts the times a saved prompt was
    #                 sent again.
    # keep_marks    — turns tagged #vision, #rule, #problem or #skill;
    #                 keeplib.py adopts them into their ledgers on read.
    # important_tags — turns tagged #important[-agent|-task|-message], and
    #                 the marks on one message (#pin, #carry, #carry-brief,
    #                 #fork-later); marklib.py adopts them into marks.csv on read.
    # done_tags     — turns tagged #done; donelib.py applies them to the
    #                 board and records each task's stretch of the chat.
    # now_tags      — turns tagged #now / #now-<column>; nowlib.py writes the
    #                 card when the agent answered without writing it.
    # think_tags    — turns tagged #think / #think-off; thinklib.py applies
    #                 the operator's think mark to the tasks they name.
    # easy_tags     — turns that easychat.py uses to set or clear Easy marks.
    # skill_uses    — the skills that ran in each turn, from skills.jsonl
    #                 beside each chat; a use without a turn is placed in
    #                 its session by time.
    _DERIVED_TABLES: dict[str, dict[str, str]] = {
        "sessions": {
            "id": "VARCHAR", "project": "VARCHAR", "agent_id": "VARCHAR",
            "created_date": "VARCHAR", "start_time": "VARCHAR", "end_time": "VARCHAR",
            "duration_min": "INTEGER", "turns_n": "INTEGER", "l1": "VARCHAR",
            "turns_json": "VARCHAR", "chat_start_line": "INTEGER", "chat_end_line": "INTEGER",
            # duration_min is the session; these are the agent's share of it,
            # the wait on the person, and exact/approx (sessions.py).
            "agent_min": "INTEGER", "waiting_min": "INTEGER", "timed": "VARCHAR",
            "helper_min": "INTEGER",
        },
        "task_mentions": {
            "task_id": "VARCHAR", "project": "VARCHAR", "agent_id": "VARCHAR",
            "session_id": "VARCHAR", "turn": "INTEGER", "at_ts": "VARCHAR", "role": "VARCHAR",
            "excerpt": "VARCHAR", "task_turn": "INTEGER",
        },
        "prompt_marks": {
            "project": "VARCHAR", "agent_id": "VARCHAR", "session_id": "VARCHAR",
            "turn": "INTEGER", "at_ts": "VARCHAR", "title": "VARCHAR", "body": "VARCHAR",
            "print": "VARCHAR",
        },
        "keep_marks": {
            "kind": "VARCHAR", "project": "VARCHAR", "agent_id": "VARCHAR",
            "session_id": "VARCHAR", "turn": "INTEGER", "at_ts": "VARCHAR",
            "title": "VARCHAR", "body": "VARCHAR",
        },
        "important_tags": {
            "kind": "VARCHAR", "project": "VARCHAR", "agent_id": "VARCHAR",
            "session_id": "VARCHAR", "turn": "INTEGER", "at_ts": "VARCHAR",
            "excerpt": "VARCHAR", "tasks": "VARCHAR",
        },
        "done_tags": {
            "project": "VARCHAR", "agent_id": "VARCHAR", "session_id": "VARCHAR",
            "turn": "INTEGER", "at_ts": "VARCHAR", "excerpt": "VARCHAR", "tasks": "VARCHAR",
            "direct_tasks": "VARCHAR",
        },
        "now_tags": {
            "project": "VARCHAR", "agent_id": "VARCHAR", "session_id": "VARCHAR",
            "turn": "INTEGER", "at_ts": "VARCHAR", "column_": "VARCHAR", "lane": "VARCHAR",
            "answered": "VARCHAR", "body": "VARCHAR",
        },
        "think_tags": {
            "kind": "VARCHAR", "project": "VARCHAR", "agent_id": "VARCHAR", "session_id": "VARCHAR",
            "turn": "INTEGER", "at_ts": "VARCHAR", "tasks": "VARCHAR", "creates": "VARCHAR",
            "capture_order": "BIGINT",
        },
        "easy_tags": {
            "agent_id": "VARCHAR", "session_id": "VARCHAR", "turn": "INTEGER",
            "at_ts": "VARCHAR", "marked": "BOOLEAN", "tasks": "VARCHAR", "capture_order": "BIGINT",
        },
        "skill_uses": {
            "project": "VARCHAR", "agent_id": "VARCHAR", "session_id": "VARCHAR",
            "turn": "INTEGER", "at_ts": "VARCHAR", "skill": "VARCHAR", "how": "VARCHAR",
        },
        "turn_prints": {
            "print": "VARCHAR", "project": "VARCHAR", "agent_id": "VARCHAR",
            "session_id": "VARCHAR", "turn": "INTEGER", "at_ts": "VARCHAR",
            "words": "INTEGER", "head": "VARCHAR", "cluster": "VARCHAR", "body": "VARCHAR",
        },
    }

    # The tables made one chat at a time (_chat_rows). A turn print's cluster
    # can change with another chat: a chat's prints are kept only while its
    # clusters are too. skill_uses is written whole.
    _PER_CHAT_TABLES = ("sessions", "task_mentions", "prompt_marks", "keep_marks", "important_tags",
                        "done_tags", "now_tags", "think_tags", "easy_tags", "turn_prints")
    # More changed chats than this in one build: every table is written whole.
    INCREMENTAL_MAX_CHANGED = 24

    def _materialize_sessions(
        self, con: duckdb.DuckDBPyConnection, derived: dict[str, Any] | None,
    ) -> None:
        """The derived tables, staged on ``con`` as ``<table>__n``, from what
        _derive last produced. (time_blocks, the view over them, is made at
        the swap.)

        A build after a few chats changed copies the other chats' rows from
        the published tables, in place and order, and writes only the changed
        chats' rows: re-encoding and re-reading every session of every
        project took most of each build, and the hooks write a chat file on
        every turn. The result is the table a full build writes, row for row
        in the same order; any doubt (no layout yet, a duplicate chat, many
        changes, a count that does not add up, an error) writes it in full.
        """
        groups: dict[str, str] = (derived or {}).get("_groups") or {}
        blocks = [
            (key, parse, acts_from, tuple(groups.get(p["key"], "") for r in parse[1] for p in r.turn_prints))
            for key, parse, acts_from in (derived or {}).get("_blocks") or []
        ]
        self._staged_layout = None
        for table in self._DERIVED_TABLES:
            if table not in self._PER_CHAT_TABLES:
                self._stage_rows(con, table, (derived or {}).get(table) or [])
        if derived is None:
            for table in self._PER_CHAT_TABLES:
                self._stage_rows(con, table, [])
            return
        old = self._chat_layout
        if old is not None:
            try:
                if (layout := self._stage_changed_chats(con, blocks, old)) is not None:
                    self._staged_layout = layout
                    self._note_build(chat_tables_written="changed_chats")
                    return
            except Exception:  # noqa: BLE001 — the full build is always right
                log.exception("incremental session tables failed — writing them in full")
        layout = []
        rows: dict[str, list[tuple]] = {table: [] for table in self._PER_CHAT_TABLES}
        for key, parse, acts_from, chat_groups in blocks:
            counts = {}
            for table in self._PER_CHAT_TABLES:
                made = self._chat_rows(table, parse[1], acts_from, chat_groups)
                rows[table].extend(made)
                counts[table] = len(made)
            layout.append(_ChatBlock(key, parse, acts_from, counts, chat_groups))
        for table in self._PER_CHAT_TABLES:
            self._stage_rows(con, table, rows[table])
        self._staged_layout = layout
        self._note_build(chat_tables_written="all_chats")

    def _stage_rows(self, con: duckdb.DuckDBPyConnection, table: str, rows: list[tuple]) -> None:
        columns = self._DERIVED_TABLES[table]
        con.execute(f"CREATE OR REPLACE TABLE {table}__n (" + ", ".join(f"{c} {t}" for c, t in columns.items()) + ")")
        self._bulk_insert(con, f"{table}__n", columns, rows)

    def _stage_changed_chats(
        self, con: duckdb.DuckDBPyConnection, blocks: list[tuple[str, tuple, float, tuple[str, ...]]],
        old: list[_ChatBlock],
    ) -> list[_ChatBlock] | None:
        """Stage the per-chat tables from the published ones and the changed
        chats' new rows; None when a full build is due instead."""
        before = {b.key: b for b in old}
        if len(before) != len(old) or len({block[0] for block in blocks}) != len(blocks):
            return None
        changed = [key for key, parse, acts_from, _ in blocks
                   if (b := before.get(key)) is None or b.parse is not parse or b.acts_from != acts_from]
        if len(changed) > self.INCREMENTAL_MAX_CHANGED:
            return None
        published = {r["table_name"] for r in self._fetch_dicts(
            con, "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main'")}
        if any(table not in published for table in self._PER_CHAT_TABLES):
            return None
        # Where each old chat's rows start in each published table.
        starts: dict[str, dict[str, int]] = {table: {} for table in self._PER_CHAT_TABLES}
        totals = dict.fromkeys(self._PER_CHAT_TABLES, 0)
        for b in old:
            for table in self._PER_CHAT_TABLES:
                starts[table][b.key] = totals[table]
                totals[table] += b.counts[table]
        for table in self._PER_CHAT_TABLES:
            # A published table that is not what the layout says: full build.
            if self._fetch_dicts(con, f"SELECT count(*) AS n FROM {table}")[0]["n"] != totals[table]:
                log.warning("session table %s does not match its layout — writing the tables in full", table)
                return None
        layout: list[_ChatBlock] = []
        fresh: dict[str, list[tuple]] = {table: [] for table in self._PER_CHAT_TABLES}
        # Per table, the new table's pieces in order: (source, first row, rows).
        pieces: dict[str, list[tuple[str, int, int]]] = {table: [] for table in self._PER_CHAT_TABLES}
        for key, parse, acts_from, chat_groups in blocks:
            b = before.get(key)
            same = b is not None and b.parse is parse and b.acts_from == acts_from
            counts = {}
            runs: dict[str, tuple[tuple[str, int, bytes], ...]] | None = {}
            for table in self._PER_CHAT_TABLES:
                keep = same and (table != "turn_prints" or (b is not None and b.groups == chat_groups))
                if keep:
                    assert b is not None
                    counts[table] = b.counts[table]
                    _add_piece(pieces[table], ("old", starts[table][key], counts[table]))
                    table_runs = b.runs.get(table) if b.runs is not None else None
                else:
                    made = self._chat_rows(table, parse[1], acts_from, chat_groups)
                    counts[table] = len(made)
                    table_runs = self._stage_chat(table, made, b, starts[table].get(key, 0), fresh[table], pieces[table])
                if runs is not None and table_runs is not None:
                    runs[table] = table_runs
                else:
                    runs = None
            layout.append(_ChatBlock(key, parse, acts_from, counts, chat_groups, runs))
        for table in self._PER_CHAT_TABLES:
            columns = self._DERIVED_TABLES[table]
            con.execute(f"CREATE OR REPLACE TEMP TABLE {table}__c ("
                        + ", ".join(f"{c} {t}" for c, t in columns.items()) + ")")
            self._bulk_insert(con, f"{table}__c", columns, fresh[table])
            # Row ids follow insertion order: a table made with ORDER BY
            # keeps it, and the pieces are taken back in the same order.
            parts = [
                f"SELECT *, {i} AS sp_piece_, rowid AS sp_row_ FROM {table if src == 'old' else table + '__c'} "
                f"WHERE rowid >= {first} AND rowid < {first + n}"
                for i, (src, first, n) in enumerate(pieces[table])
            ]
            cols = ", ".join(columns)
            if parts:
                con.execute(f"CREATE OR REPLACE TABLE {table}__n AS SELECT {cols} FROM ("
                            + " UNION ALL ".join(parts) + ") ORDER BY sp_piece_, sp_row_")
            else:
                self._stage_rows(con, table, [])
            con.execute(f"DROP TABLE IF EXISTS {table}__c")
            want = sum(n for _, _, n in pieces[table])
            if self._fetch_dicts(con, f"SELECT count(*) AS n FROM {table}__n")[0]["n"] != want:
                log.warning("staged %s has the wrong row count — writing the tables in full", table)
                return None
        return layout

    def _stage_chat(self, table: str, made: list[tuple], b: _ChatBlock | None, start: int,
                    fresh: list[tuple], pieces: list[tuple[str, int, int]]) -> tuple[tuple[str, int, bytes], ...] | None:
        """A changed chat's rows of ``table`` into ``pieces``: a session whose
        rows are the ones published (same id, count and digest) is copied
        from the published table at its place; the others go to ``fresh``,
        to be written. The chat's session runs, for its next change."""
        at = list(self._DERIVED_TABLES[table]).index("id" if table == "sessions" else "session_id")
        runs = _session_runs(made, at)
        old_runs = b.runs.get(table) if b is not None and b.runs is not None else None
        published: dict[str, tuple[int, int, bytes]] = {}
        offset = 0
        for sid, n, digest in old_runs or ():
            published[sid] = (offset, n, digest)
            offset += n
        if runs is None or old_runs is None or len(published) != len(old_runs):
            _add_piece(pieces, ("new", len(fresh), len(made)))
            fresh.extend(made)
            return runs
        row = 0
        for sid, n, digest in runs:
            hit = published.get(sid)
            if hit is not None and hit[1:] == (n, digest):
                _add_piece(pieces, ("old", start + hit[0], n))
            else:
                _add_piece(pieces, ("new", len(fresh), n))
                fresh.extend(made[row:row + n])
            row += n
        return runs

    @staticmethod
    def _fetch_dicts(con: duckdb.DuckDBPyConnection, sql: str) -> list[dict[str, Any]]:
        cur = con.execute(sql)
        names = [d[0] for d in cur.description or []]
        return [dict(zip(names, row)) for row in cur.fetchall()]

    @staticmethod
    def _bulk_insert(
        con: duckdb.DuckDBPyConnection, table: str, columns: dict[str, str],
        rows: list[tuple],
    ) -> None:
        """Rows into ``table`` through DuckDB's JSON reader, from a temp file.

        ``executemany`` binds row by row: 10k sessions took ~20 s that way,
        and 850 turn prints were most of a 3 s rebuild — against ~30 ms
        staged through a file. JSON rather than CSV because a turn's text
        holds newlines and quotes, and NULL, '' and a string are three
        different things that all come back as written.
        """
        if not rows:
            return
        import tempfile

        keys = list(columns)
        fd, tmp_path = tempfile.mkstemp(prefix="sp-rows-", suffix=".ndjson")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                # Streamed: one string of every row would double the build's peak.
                fh.writelines(_ndjson_line(keys, r) + "\n" for r in rows)
            spec = "{" + ", ".join(f"'{c}':'{t}'" for c, t in columns.items()) + "}"
            con.execute(
                f"INSERT INTO {table} SELECT * FROM read_ndjson("
                f"'{_sql_escape(tmp_path)}', columns={spec})"
            )
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def _load_agents(self, projects: Iterable[ProjectFolder], *, agent: str = "") -> list[dict[str, Any]]:
        agents: list[dict[str, Any]] = []
        for pf in projects:
            if pf.chats_root is None:
                continue
            for _p, _a, chat in chatstore.iter_chats(self.data_root, pf.code, has="meta.json"):
                meta_path = chat / "meta.json"
                obj = self._read_meta(meta_path)
                if obj is None:
                    continue
                if agent and str(obj.get("agent_id", meta_path.parent.name) or "") != agent:
                    continue
                agents.append(self._agent_of(obj, meta_path, pf.code))
        return agents

    @staticmethod
    def _agent_of(obj: dict[str, Any], meta_path: Path, code: str) -> dict[str, Any]:
        """A chat's meta.json as an agent row."""
        says_whose = "agent_id" in obj
        # Normalise + fill defaults so response models never explode.
        obj.setdefault("agent_id", meta_path.parent.name)
        obj.setdefault("agent_name", obj["agent_id"])  # So a nameless chat reads as named by its id.
        obj.setdefault("chat_title", "")
        obj.setdefault("tool", "")
        obj.setdefault("session_ref", "")
        obj.setdefault("cwd", "")
        obj.setdefault("agent_group", "")
        obj.setdefault("project", code)
        obj.setdefault("parent_agent_id", None)
        obj.setdefault("created_date", "")
        obj.setdefault("last_active", "")
        obj.setdefault("message_count", 0)
        obj.setdefault("l1_headline", "")
        obj.setdefault("files_touched", [])
        obj.setdefault("tags", [])
        obj.setdefault("goals_declared", [])
        obj.setdefault("decisions_made", [])
        obj.setdefault("root_goal_id", None)
        obj.setdefault("schema_version", 1)
        obj["_chat_path"] = str(meta_path.parent / "chat.md")
        obj["_folder"] = meta_path.parent.name
        obj["_says_whose"] = says_whose
        return obj

    @staticmethod
    def _read_meta(meta_path: Path) -> dict[str, Any] | None:
        try:
            with open(meta_path, encoding="utf-8") as fh:
                obj = json.load(fh)
        except (OSError, json.JSONDecodeError) as e:
            log.warning("skip agent %s: %s", meta_path, e)
            return None
        if not isinstance(obj, dict):
            # Valid JSON, not an object ("[]", "null"): one such file
            # must not stop every chat from loading.
            log.warning("skip agent %s: meta.json is not an object", meta_path)
            return None
        return obj

    def _reload_agents(self, agents: list[dict[str, Any]], chats: set[Path]) -> list[dict[str, Any]]:
        """The last build's agents with these chats' metas read again, in
        place: what _load_agents gives when only these chats changed. A chat
        that is new, gone or unreadable needs the full walk."""
        if not chats:
            return agents
        out = []
        seen = set()
        for old in agents:
            folder = Path(old["_chat_path"]).parent
            if folder not in chats:
                out.append(old)
                continue
            seen.add(folder)
            meta_path = folder / "meta.json"
            obj = self._read_meta(meta_path) if os.path.exists(meta_path) else None
            if obj is None:
                raise _FullWalkNeeded()
            out.append(self._agent_of(obj, meta_path, chatstore.project_folder_of(folder)))
        if seen != chats:
            raise _FullWalkNeeded()
        return out

    # ------------------------------------------------------------------
    # Public read helpers
    # ------------------------------------------------------------------

    @contextmanager
    def read_request(self, *, share_snapshot: bool = False) -> Iterator[None]:
        read = _ReadRequest(self)
        parent = self._read_request() if share_snapshot else None
        if parent is not None:
            # Each scope ends independently. Serialize use of the shared cursor.
            with parent.lock:
                read.snapshot = parent.pinned(self)
                read.snapshot.owners += 1
                read.lock = parent.lock
        token = _request_read.set(read)
        try:
            yield
        finally:
            _request_read.reset(token)
            read.reset(end=True)

    def _read_request(self) -> _ReadRequest | None:
        read = _request_read.get()
        return read if read is not None and read.store is self else None

    def _pin_read(self) -> _PublishedRead:
        while True:
            before = self._published
            cursor = self._reader.cursor()
            keep = False
            try:
                cursor.execute("BEGIN TRANSACTION")
                # The revision is a table read. It pins DuckDB's catalog
                # even if a rebuild commits before the request's next query.
                row = cursor.execute("SELECT revision FROM _sp_publication").fetchone()
                if row is None:
                    raise RuntimeError("missing ViewStore publication")
                for publication in (before, self._publishing, self._published):
                    if publication is not None and publication.revision == row[0]:
                        keep = True
                        return _PublishedRead(cursor, publication)
                # More than one publication passed this reader. Retry with
                # a fresh transaction rather than mixing catalog and metadata.
            finally:
                if not keep:
                    cursor.close()

    def _metadata(self) -> _Publication:
        if (read := self._read_request()) is not None:
            with request_profile.view_lock(read.lock):
                if read.store is self:
                    return read.pinned(self).metadata
        return self._published

    @property
    def view_mtime(self) -> float:
        return self._metadata().mtime

    @property
    def stamps(self) -> dict[str, float]:
        """When each area last changed: chats, tasks, scans, rest."""
        return self._metadata().stamps.copy()

    @property
    def projects(self) -> list[ProjectFolder]:
        return list(self._metadata().projects)

    @property
    def scans_csv_path(self) -> Path:
        return self._scans_csv()

    @property
    def load_errors(self) -> list[dict[str, str]]:
        return self._metadata().errors

    def captured_agents(self, agent: str = "") -> list[dict[str, Any]]:
        """Read chat metadata from disk independently of any staged rebuild.
        One agent is read from the folders that carry its id. Every chat is
        read when none of them holds it, or when one does not say whose it
        is: where case does not count, the folder may be another agent's.
        Raises when one agent is asked for, is not found, and may be in a folder
        that cannot be opened: who asks for one decides by the answer."""
        if chatstore.names_a_folder(agent):
            found = ((code, chat / "meta.json") for code, chat in
                     chatstore.folders_of(self.data_root, agent, has="meta.json") if not code.startswith("."))
            own = memberships.own_rows(agent, [self._agent_of(obj, path, code) for code, path in found
                                               if (obj := self._read_meta(path)) is not None])
            if own:
                return own
        rows = self._load_agents(self._discover_projects(), agent=agent)
        if agent and not rows and chatstore.may_have_chat(self.data_root, agent, unseen=True):
            raise PermissionError(errno.EACCES, f"the chat of {agent} may be in a folder that cannot be opened")
        return rows

    def agent_snapshot(self) -> list[dict[str, Any]]:
        """Read-only reference to the last published agent list."""
        return self._published.agents or []

    def agents(self) -> list[dict[str, Any]]:
        return list(self._metadata().agents or [])

    @staticmethod
    def _fetch(cursor: duckdb.DuckDBPyConnection, sql: str, params: tuple) -> tuple[list[str], list[tuple]]:
        cur = cursor.execute(sql, params)
        cols = [d[0] for d in cur.description] if cur.description else []
        return cols, cur.fetchall()

    def _read_rows(self, sql: str, params: tuple) -> tuple[list[str], list[tuple]]:
        if (read := self._read_request()) is not None:
            with request_profile.view_lock(read.lock):
                if read.store is self:
                    return self._fetch(read.pinned(self).cursor, sql, params)
        cursor = self._reader.cursor()
        try:
            return self._fetch(cursor, sql, params)
        finally:
            cursor.close()

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        cols, rows = self._read_rows(sql, params)
        if (profile := request_profile.counts.get()) is not None:
            profile.charge("sql_rows", len(rows))
        return [dict(zip(cols, row)) for row in rows]

    def query_one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Empty-view fall-backs (so endpoints never 500 when data is missing)
# ---------------------------------------------------------------------------


def _empty_scans_sql() -> str:
    return """
SELECT
    CAST(NULL AS VARCHAR) AS id,
    CAST(NULL AS VARCHAR) AS created_date,
    CAST(NULL AS VARCHAR) AS created_time,
    CAST(NULL AS VARCHAR) AS project,
    CAST(NULL AS VARCHAR) AS agent_id,
    CAST(NULL AS VARCHAR) AS l1,
    CAST(NULL AS INTEGER) AS files_n,
    CAST(NULL AS INTEGER) AS lines_add,
    CAST(NULL AS INTEGER) AS lines_del,
    CAST(NULL AS INTEGER) AS decisions_n,
    CAST(NULL AS VARCHAR) AS scope,
    CAST(NULL AS VARCHAR) AS md_ref
WHERE FALSE
"""
