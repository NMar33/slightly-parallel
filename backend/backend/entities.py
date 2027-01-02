"""Entity registry — single source of truth for the mutual CSV tables.

Every "mutual" entity (standups, goals, decisions, ... — the lens and library
tables that live as ``{data_root}/{name}.csv`` + a rich MD detail file per row)
is described once here. From this registry we derive:

- the DuckDB view over the CSV (numeric columns cast, missing file → typed
  empty view so queries never hit unknown-column binder errors),
- the CSV header used when the API appends new rows,
- the MD detail directory and id prefix used by the generic create endpoint.

Adding a new entity = adding one ``Entity`` entry below (plus, optionally, a
response model). No other code change is required for list/detail/create.
"""

from __future__ import annotations

from typing import Any

from dataclasses import dataclass, field

from . import membership_fold as _membership_fold
from .hookshared import ANY_AGENT_PREFIX as _ANY_AGENT_PREFIX, QUOTE_SPANS_FILE as _QUOTE_SPANS_FILE


@dataclass(frozen=True)
class Entity:
    """One mutual CSV-backed table."""

    name: str                       # singular key, e.g. "decision"
    csv: str                        # file name at data_root, e.g. "decisions.csv"
    detail_dir: str                 # MD detail folder, e.g. "decision_details"
    view: str                       # DuckDB view name, e.g. "decisions_mutual"
    id_prefix: str                  # minted-id prefix, e.g. "dc_"
    columns: tuple[str, ...]        # canonical CSV column order (header row)
    int_columns: frozenset[str] = field(default_factory=frozenset)
    float_columns: frozenset[str] = field(default_factory=frozenset)
    response_key: str = ""          # JSON key wrapping a single row ("" → name)
    list_key: str = ""              # JSON key wrapping list rows ("" → name+"s")
    headline_field: str = "l1"      # the row's one-line summary field
    # Fields that seed the deterministic id. Empty → the classic quintet
    # (created_date, created_time, project, agent_id, headline). Entities
    # whose natural identity is finer than a minute (timers) list their own.
    id_fields: tuple[str, ...] = ()
    # Extra columns exposed in the DuckDB view but not part of the canonical
    # CSV header (legacy-only fields, defaulted when the file lacks them).
    view_extras: tuple[str, ...] = ()
    # Legacy header names accepted for a canonical column, tried in order
    # after the canonical name itself (e.g. created_date ← date).
    aliases: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Attribute on ProjectFolder naming a per-project CSV that also feeds this
    # entity's view (e.g. projects/<code>/goals.csv), or "" for none.
    project_overlay: str = ""
    # Columns the generic /api/<base>/{id}/update endpoint may change.
    # Empty = the entity is append-only (no update route registered).
    mutable_fields: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not self.response_key:
            object.__setattr__(self, "response_key", self.name)
        if not self.list_key:
            object.__setattr__(self, "list_key", f"{self.name}s")

    @property
    def view_columns(self) -> tuple[str, ...]:
        return self.columns + self.view_extras

    def sql_type(self, col: str) -> str:
        if col in self.int_columns:
            return "INTEGER"
        if col in self.float_columns:
            return "DOUBLE"
        return "VARCHAR"


def _e(
    name: str,
    csv: str,
    detail_dir: str,
    id_prefix: str,
    columns: tuple[str, ...],
    *,
    ints: tuple[str, ...] = (),
    floats: tuple[str, ...] = (),
    view: str | None = None,
    response_key: str = "",
    list_key: str = "",
    headline_field: str = "l1",
    view_extras: tuple[str, ...] = (),
    aliases: dict[str, tuple[str, ...]] | None = None,
    project_overlay: str = "",
    mutable: tuple[str, ...] = (),
    id_fields: tuple[str, ...] = (),
) -> Entity:
    return Entity(
        name=name,
        csv=csv,
        detail_dir=detail_dir,
        view=view or f"{csv.removesuffix('.csv')}_mutual",
        id_prefix=id_prefix,
        columns=columns,
        int_columns=frozenset(ints),
        float_columns=frozenset(floats),
        response_key=response_key,
        list_key=list_key,
        headline_field=headline_field,
        view_extras=view_extras,
        aliases=aliases or {},
        project_overlay=project_overlay,
        mutable_fields=frozenset(mutable),
        id_fields=id_fields,
    )


# ---------------------------------------------------------------------------
# The registry. Order matters only for docs; keys are the singular names the
# create endpoints use.
# ---------------------------------------------------------------------------

DONE_MOVE_COLUMN = "done_move"
CREATE_FOLLOWUPS_COLUMN = "create_followups"
DONE_MOVE_REOPENED = ":reopened"


ENTITIES: dict[str, Entity] = {
    e.name: e
    for e in (
        # ---------------- Lenses ----------------
        _e(
            "standup", "standups.csv", "standup_details", "st_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "l1", "goals_open_n", "goals_closed_n", "blockers_n",
                "hours_today", "md_ref",
                # The day this standup covers (YYMM-DD). It is written the
                # next time anyone works on the project, so not created_date.
                "for_date",
            ),
            ints=("goals_open_n", "goals_closed_n", "blockers_n"),
            floats=("hours_today",),
            # The text can be corrected after a refusal or a warning; the
            # headline and the day are not columns an agent may rewrite.
            mutable=("goals_open_n", "goals_closed_n", "blockers_n", "hours_today"),
        ),
        _e(
            "goal", "goals.csv", "goal_details", "g_",
            (
                "id", "created_date", "project", "agent_id", "goal_text",
                "parent_goal_id", "related", "time_est", "confidence_pct",
                "success_comment", "status", "children_n", "retro_outcome",
                "md_ref", "sprint_id",
            ),
            ints=("confidence_pct", "children_n"),
            headline_field="goal_text",
            mutable=("status", "retro_outcome", "confidence_pct",
                     "success_comment", "sprint_id", "time_est"),
            view_extras=("retro_date", "retro_notes"),
            aliases={"created_date": ("date",)},
            project_overlay="goals_csv",
        ),
        _e(
            "activity", "activity.csv", "activity_details", "ac_",
            (
                "id", "created_date", "start_time", "end_time", "duration_min",
                "project", "agent_id", "goal_id", "activity_type", "summary",
                "files_touched_n", "md_ref",
            ),
            ints=("duration_min", "files_touched_n"),
            list_key="activity",
            headline_field="summary",
            view_extras=("related_goal_id", "files_touched"),
            aliases={
                "created_date": ("date",),
                "goal_id": ("related_goal_id",),
                "related_goal_id": ("goal_id",),
            },
            project_overlay="activity_csv",
        ),
        _e(
            "decision", "decisions.csv", "decision_details", "dc_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "decision_text", "rationale", "source", "related_goal_id",
                "files_affected_n", "alternatives_n", "md_ref",
                # minor · normal · major: what undoing it would cost. An older
                # row has none and reads as normal.
                "weight",
            ),
            ints=("files_affected_n", "alternatives_n"),
            mutable=("weight", "tags"),
            headline_field="decision_text",
            view_extras=("tags",),
            aliases={"created_date": ("date",)},
            project_overlay="decisions_csv",
        ),
        # Visions, problems and rules are posted by agents or kept by the
        # operator tagging a message (#vision, #problem, #rule — keeplib.py).
        # A kept row says so in `source`, points at the tagged turn, and
        # counts the versions of its interpretation. `tags` groups an entry
        # (comma-separated, one entry in several groups) for filtering and
        # copying a set of them at once.
        _e(
            "vision", "visions.csv", "vision_details", "vs_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "l1", "category", "related_goal_id", "impact", "effort",
                "md_ref", "source", "session_id", "source_turn", "versions_n",
                "tags", "archived_at",
            ),
            ints=("source_turn", "versions_n"),
            mutable=("category", "impact", "effort", "tags", "archived_at"),
        ),
        _e(
            # A publish card: a message the operator tagged #publish — what
            # shipped and is worth telling. Kept as typed; the operator's
            # edits of its text are its versions (keeplib). The Publish page
            # (publishlib.py) places cards into documents.
            "publish", "publish.csv", "publish_details", "pu_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "l1", "md_ref", "source", "session_id", "source_turn", "versions_n",
                "tags", "archived_at",
            ),
            ints=("source_turn", "versions_n"),
            mutable=("tags",),
            list_key="publish",
        ),
        _e(
            # An entry point: the outside of a project — a topic the
            # operator opens and comes back to, with its ways in, the feed
            # of where it stopped and the screenshots (entrypointlib.py).
            # Kept from a #entrypoint message; the agent writes the record
            # (What, Where, How, State, Next), in versions. `topic` is its
            # name; `state` active · paused · dead (`status` open/closed is
            # kept beside it for older readers); `no_project` marks a thing
            # filed under Slightly Parallel's own project; `home` the folder
            # an agent starts in.
            "entrypoint", "entrypoints.csv", "entrypoint_details", "ep_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "l1", "topic", "status", "md_ref", "source", "session_id",
                "source_turn", "versions_n", "tags", "archived_at",
                "state", "no_project", "home",
            ),
            ints=("source_turn", "versions_n"),
            mutable=("topic", "status", "tags"),
        ),
        _e(
            "problem", "problems.csv", "problem_details", "pb_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "l1", "severity", "status", "related_goal_id", "resolved_date",
                "md_ref", "source", "session_id", "source_turn", "versions_n",
                "tags", "archived_at",
            ),
            ints=("source_turn", "versions_n"),
            mutable=("status", "severity", "resolved_date", "tags", "archived_at"),
        ),
        _e(
            "rule", "rules.csv", "rule_details", "rl_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "l1", "kind", "severity", "status", "related_incident",
                "related_goal_id", "md_ref", "source", "session_id",
                "source_turn", "versions_n", "tags", "auto", "archived_at",
            ),
            ints=("source_turn", "versions_n"),
            # auto = "yes": the rule reaches every agent in every project,
            # through the capture hook's notice at the start of a session.
            mutable=("status", "severity", "kind", "tags", "auto"),
        ),
        # Skills: procedures an agent loads when a task matches. Kept from a
        # #skill message (the agent drafts SKILL.md from the session) or
        # written on the Skills page. SKILL.md and its files live in versions
        # (skilllib.py); `name` is the folder name every tool reads.
        _e(
            "skill", "skills.csv", "skill_details", "sk_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "l1", "name", "description", "status", "md_ref", "source",
                "session_id", "source_turn", "versions_n", "tags", "archived_at",
            ),
            ints=("source_turn", "versions_n"),
            mutable=("status", "tags"),
        ),
        # Artifacts: a folder an agent writes under the Slightly Parallel directory —
        # a dataset, a document, a page, an app — kept from an #artifact
        # message or registered on the Artifacts page. The folder is the
        # artifact; the row is its record (artifactlib.py).
        _e(
            "artifact", "artifacts.csv", "artifact_details", "ar_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "l1", "name", "kind", "description", "status", "path",
                "files_n", "bytes", "updated_at", "md_ref", "source",
                "session_id", "source_turn", "tags", "archived_at",
            ),
            ints=("source_turn", "files_n", "bytes"),
            mutable=("status", "tags"),
        ),
        _e(
            "sprint", "sprints.csv", "sprint_details", "sp_",
            (
                "id", "created_date", "started_date", "ended_date", "name",
                "theme", "projects", "time_budget_h", "bet_days", "status",
                "confidence_pct", "goals_declared_n", "goals_shipped_n",
                "md_ref",
            ),
            ints=("confidence_pct", "goals_declared_n", "goals_shipped_n",
                  "bet_days"),
            floats=("time_budget_h",),
            headline_field="name",
            mutable=("status", "ended_date", "started_date", "theme", "name",
                     "time_budget_h", "bet_days", "confidence_pct",
                     "goals_declared_n", "goals_shipped_n"),
        ),
        _e(
            "file", "files.csv", "file_details", "fl_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "l1", "prev_file_id", "trigger_lens", "trigger_id",
                "files_important_n", "files_ignored_n", "md_ref",
            ),
            ints=("files_important_n", "files_ignored_n"),
            mutable=("files_important_n", "files_ignored_n"),
        ),
        _e(
            # The architecture ledger: what each scan did to the shape of the
            # system. One row per change — op (add · change · remove) on a
            # typed, named entity (routers/architecture.py holds the
            # vocabulary: 8 groups, 24 types, per-type fields) — plus one
            # check-receipt row per answered form (op "check", fields JSON
            # carrying the groups looked at), which is what closes the scan
            # and hook reminders even when nothing changed. `path` is a JSON
            # list of repo anchors; `fields` a JSON object of the type's
            # extra fields. Append-only. The old kind/area/supersedes ledger
            # is archived as architecture_2608.csv, not loaded.
            "architecture", "architecture.csv", "architecture_details", "ar_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "name", "op", "type", "path", "note", "fields", "task",
                "decision", "trigger_lens", "trigger_id", "md_ref",
            ),
            list_key="architecture",
            headline_field="name",
        ),
        # ---------------- Library ----------------
        _e(
            "idea", "ideas.csv", "idea_details", "id_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "title", "tags", "md_ref",
            ),
            headline_field="title",
        ),
        # Notes: the long texts agents write for the operator (notelib.py).
        # The first eight columns are the old library lens's; the rest came
        # with the Notes page and are added to an old header
        # on the first write. Versions, pictures and the operator's marks
        # are ledgers of their own (NOTE_*_COLUMNS below).
        _e(
            "note", "notes.csv", "note_details", "nt_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "title", "tags", "md_ref",
                "kind", "task_id", "entrypoint_id", "replaces", "versions_n",
                "updated_at", "updated_by", "archived_at",
            ),
            ints=("versions_n",),
            headline_field="title",
        ),
        # The prompt library. Rows are harvested from the chat logs by
        # promptlib.py rather than posted by an agent — the operator already
        # typed the prompt, and capture already has it verbatim; a second
        # copy written by an agent can only disagree with the first. The
        # text itself lives in the detail document, one section per version.
        _e(
            "prompt", "prompts.csv", "prompt_details", "pm_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "title", "tags", "status", "source", "session_id",
                "source_turn", "versions_n", "marks", "archived_at", "md_ref",
            ),
            ints=("source_turn", "versions_n"),
            mutable=("title", "tags", "status", "marks", "archived_at"),
            headline_field="title",
        ),
        # A run of a prompt, judged. One row per (prompt, session, turn) —
        # the operator's four ratings of what that send produced. Rated on
        # the prompt page, rolled up per version. Automatic facts about the
        # run (turns, follow-ups, what was posted) are derived beside it and
        # never stored: a fact recomputed from the log cannot go stale.
        _e(
            "prompt_run", "prompt_runs.csv", "prompt_run_details", "pn_",
            (
                "id", "prompt_id", "session_id", "turn", "rated_at",
                "task_success", "regression", "intervention", "score", "note",
            ),
            ints=("turn", "score"),
            mutable=("task_success", "regression", "intervention", "score", "note"),
            headline_field="note",
            id_fields=("prompt_id", "session_id", "turn"),
        ),
        # ---------------- Boards ----------------
        _e(
            "task", "tasks.csv", "task_details", "tk_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "title", "status", "priority", "assignee", "due_date",
                "lane", "lane_kind", "lane_choice", "tags", "position", "impact", "effort", "tokens",
                "novelty", "projects", "sprint_id", "archived_at",
                "resurface_on", "resurface_to", "resurface_every_days",
                "resurfaced_at", "remember", "today_on",
                "stack_id", "stack_head_at",
                # Agent-done automation: auto_manage ('yes' lets an agent's
                # report move the card to review), evidence_required ('yes'
                # asks the reporting agent for proof, guided by the named
                # evidence prompt), and the report/move stamps the badges
                # read. The operator's next status change clears the stamps.
                "auto_manage", "evidence_required", "evidence_prompt",
                "agent_done_at", "agent_done_by", "agent_done_note", "handover_note_id", "handover_note_version",
                "agent_moved_at",
                # A short-lived record of accepted report payloads.
                "report_receipts",
                # Messages from returns already committed to this task that
                # still need recording or confirmation in the message ledger.
                "review_outbox",
                # The operator's think mark (thinklib.py): when it was set
                # and by whom. While it is on, an agent never starts,
                # moves or finishes the task.
                "think_at", "think_by",
                "easy_at", "easy_by", "easy_taken_at", "easy_taken_by", "easy_seen_commands", "easy_last_capture",
                "sudo_transaction",
                # The last #done move and whether the task has since left done.
                DONE_MOVE_COLUMN,
                "md_ref",
                # The history and title work owed by the accepted create.
                CREATE_FOLLOWUPS_COLUMN,
                # Immutable birth origin: "" (legacy) | "human" | "agent".
                "origin",
                # The task this one is a step of: one level, no chains (taskteam.py).
                "part_of",
            ),
            ints=("position",),
            # The id seed must include the title: without it, two tasks
            # created in the same minute minted the same id and the second
            # one silently became an idempotent re-post of the first.
            headline_field="title",
        ),
        # Manual time tracking. A running timer is simply a row with no
        # ended_at, so the clock survives reloads, browser restarts, and
        # server restarts — the server is the only authority on elapsed time.
        _e(
            "time_entry", "time_entries.csv", "time_entry_details", "tm_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "started_at", "ended_at", "paused_at", "paused_total_sec",
                "duration_min", "share_pct", "goal_id", "sprint_id", "note",
                "md_ref",
                # The task the time went to, and who wrote the row: "" (a
                # person, by hand or the clock) or "auto" (the auto-timer,
                # timeauto.py — its share tops a manual timer up to 100%).
                "task_id", "source",
            ),
            ints=("paused_total_sec", "duration_min", "share_pct"),
            list_key="time_entries",
            headline_field="note",
            id_fields=("created_date", "started_at", "project", "agent_id", "sprint_id", "note"),
            mutable=(
                "started_at", "ended_at", "duration_min", "share_pct",
                "goal_id", "sprint_id", "note", "task_id",
            ),
        ),
        # Prefix differs from scans' historical "sn_" to keep id namespaces
        # disjoint.
        _e(
            "snippet", "snippets.csv", "snippet_details", "snp_",
            (
                "id", "created_date", "created_time", "project", "agent_id",
                "label", "command", "position", "md_ref",
            ),
            ints=("position",),
            headline_field="label",
        ),
    )
}

# task_events.csv is append-only history, not a full Entity (no MD detail,
# no create endpoint) — but its view needs the same typed-empty treatment.
#: A task is finished in these two statuses, and nowhere else. Every reader
#: lowercases before it compares: the board writes "done", an import or an
#: older row can carry "Done", and a day's numbers must count it once.
DONE_STATUSES = ("done", "done-archived")


def is_done(status: Any) -> bool:
    return str(status or "").strip().lower() in DONE_STATUSES


TASK_EVENT_COLUMNS: tuple[str, ...] = (
    "event_id", "task_id", "timestamp", "actor", "field", "old_value",
    "new_value",
)

# task_links.csv — edges between tasks (blocks / relates / parent). An edge
# ledger, not a column: a link belongs to two rows, may cross projects, and
# must be visible from both ends.
TASK_LINK_COLUMNS: tuple[str, ...] = (
    "id", "from_id", "to_id", "kind", "created_at", "actor",
)
TASK_LINK_KINDS: tuple[str, ...] = ("blocks", "relates", "parent")

# Operator-drawn connections between two agents on the timeline — why one
# lane exists next to another. Kinds are the reasons Slightly Parallel knows about;
# style is how the line is drawn; the note is what the dot on it says.
AGENT_LINK_COLUMNS: tuple[str, ...] = (
    "id", "project", "from_id", "to_id", "kind", "style", "note",
    "from_at", "to_at", "created_at", "actor",
)
# Which projects an agent is in beyond the one its chat started in, its home
# and its task level: one row per act, folded by
# membership_fold.py — that module owns the columns, the hooks load it.
AGENT_MEMBERSHIP_COLUMNS: tuple[str, ...] = _membership_fold.COLUMNS
AGENT_LINK_KINDS: tuple[str, ...] = ("branch", "subagent", "handoff", "same-work", "relates")
AGENT_LINK_STYLES: tuple[str, ...] = ("solid", "dashed", "dotted")
AGENT_LINK_DEFAULT_STYLE: dict[str, str] = {
    "branch": "solid", "subagent": "solid", "handoff": "dashed", "same-work": "dotted",
    "relates": "dotted",
}

# Story notes — the value of a task written down in the moment it is clear:
# a typed, templated, atomic paragraph that later becomes part of an
# article, a release note, a report, a FAQ, or a page. Agents write them too.
TASK_NOTE_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "project", "type", "template", "body", "created_at",
    "updated_at", "actor",
)
TASK_NOTE_TYPES: tuple[str, ...] = ("article", "post", "release", "report", "faq", "prompt")

# task_evidence.csv — what an agent showed for a finished task: text items
# and image files (stored under task_evidence/<task_id>/ at the data root,
# `body` holds the text or the file's relative path).
TASK_EVIDENCE_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "project", "agent_id", "created_at", "kind", "title",
    "body",
)
# text and image are the proof; files and change are the account of the work
# itself, in the file entry's and the architecture form's own words
# (evidence_items.py). Their body is JSON in the same column.
TASK_EVIDENCE_KINDS: tuple[str, ...] = ("text", "image", "files", "change")

# Storyboard documents: notes arranged in order, plus free text, per kind.
DOC_COLUMNS: tuple[str, ...] = (
    "id", "project", "kind", "title", "status", "created_at", "updated_at", "actor",
)
DOC_KINDS: tuple[str, ...] = ("article", "post", "release", "report", "faq", "page")
DOC_ITEM_COLUMNS: tuple[str, ...] = ("id", "doc_id", "position", "note_id", "text")
# A version: the finished text of a document, from an agent (doc_version)
# or pasted by the operator, with an optional one-line note.
DOC_VERSION_COLUMNS: tuple[str, ...] = ("id", "doc_id", "created_at", "agent_id", "body", "note")

# Press releases: the operator's request (permission for one agent note)
# and the screenshots an agent sends back with the piece.
STORY_REQUEST_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "project", "type", "created_at", "actor", "status",
    "focus", "brief_id", "style_id", "note_id", "agent_id", "fulfilled_at",
)
STORY_REQUEST_STATUSES: tuple[str, ...] = ("open", "fulfilled", "cancelled")
STORY_IMAGE_COLUMNS: tuple[str, ...] = (
    "id", "note_id", "task_id", "project", "title", "path", "width", "height",
    "bytes", "created_at",
)

# Calendar: the operator's own dates on a project — meetings, deadlines,
# reminders, notes on a day — beside the dates the work already carries.
CALENDAR_ENTRY_COLUMNS: tuple[str, ...] = (
    "id", "project", "kind", "date", "time", "end_date", "end_time", "title",
    "body", "task_id", "milestone_id", "people", "link", "status",
    "created_at", "updated_at", "actor",
)
CALENDAR_ENTRY_KINDS: tuple[str, ...] = ("meeting", "deadline", "reminder", "note", "event")
CALENDAR_ENTRY_STATUSES: tuple[str, ...] = ("open", "done", "cancelled")

# Milestones: an outcome the code is for, with the check that says when it
# is true and the tasks feeding it. Tasks join through a link ledger, so
# the task schema stays as it is.
MILESTONE_COLUMNS: tuple[str, ...] = (
    "id", "project", "title", "outcome", "check", "target_date", "reached_date",
    "status", "position", "created_at", "updated_at", "actor", "proof",
)
MILESTONE_STATUSES: tuple[str, ...] = ("planned", "active", "reached", "dropped")
MILESTONE_TASK_COLUMNS: tuple[str, ...] = ("id", "milestone_id", "task_id", "created_at", "actor")

# Cores (corelib.py): the program's core elements, named by the operator,
# each with its story (notes) and what is attached to it (links).
CORE_COLUMNS: tuple[str, ...] = (
    "id", "project", "name", "type", "reason", "status", "position",
    "tracking_on", "tracking_until", "created_at", "updated_at", "actor", "off_at",
)
CORE_TYPES: tuple[str, ...] = (
    "capability", "feature", "interface", "store", "integration", "internals", "workflow", "experiment",
)
CORE_STATUSES: tuple[str, ...] = ("view", "off")
# A note: the operator's text as typed (text) and the agent's comment; who
# wrote it; kind founding (the #core-new message) · note (#core-note) ·
# auto (an agent's one line on finishing work, tracking on); approval.
CORE_NOTE_COLUMNS: tuple[str, ...] = (
    "id", "core_id", "at", "author", "kind", "text", "comment",
    "task_id", "session_id", "turn", "approved_at", "approved_by",
)
# A link: task · anchor (file or file:symbol) · map (a map row's name) ·
# release · vision · decision · message (agent_id#turn).
CORE_LINK_COLUMNS: tuple[str, ...] = ("id", "core_id", "kind", "target", "note", "at", "actor")
# What happened to a core itself, for its history: created · tracking_on
# (value: the end date, or empty for none) · tracking_off · off · view.
CORE_EVENT_COLUMNS: tuple[str, ...] = ("id", "core_id", "at", "kind", "value", "actor")

# Entry points (entrypointlib.py): the ways in of a topic, the feed of
# where it stopped, the screenshots of its ways in, and the topic of a task.
# A way in: kind page · site · app · file · folder · script · artifact.
ENTRYPOINT_WAY_COLUMNS: tuple[str, ...] = (
    "id", "entrypoint_id", "name", "kind", "url", "path", "command", "folder", "port",
    "note", "position", "created_at", "updated_at", "actor", "removed_at",
)
ENTRYPOINT_WAY_KINDS: tuple[str, ...] = ("page", "site", "app", "file", "folder", "script", "artifact")
ENTRYPOINT_STATES: tuple[str, ...] = ("active", "paused", "dead")
# A message of "where it stopped": the operator's or an agent's (author).
ENTRYPOINT_STOP_COLUMNS: tuple[str, ...] = (
    "id", "entrypoint_id", "at", "author", "text", "task_id", "removed_at", "turn",
)
# A screenshot of a way in: the file under entrypoint_shots/<ep>/, the chat
# it was taken in (agent_id), and the shot it replaced.
ENTRYPOINT_SHOT_COLUMNS: tuple[str, ...] = (
    "id", "entrypoint_id", "way_id", "file", "caption", "at", "author", "agent_id",
    "replaces", "removed_at", "width", "height", "turn",
)
# A task's topic: one row per task (an empty entrypoint_id clears it). A
# ledger, so the task schema stays as it is.
TASK_TOPIC_COLUMNS: tuple[str, ...] = ("id", "task_id", "entrypoint_id", "at", "actor")
# An operator's #entrypoint command; the id is the kept id the hook named.
# ``how``: pending (not chosen yet), name (the exact name of a named topic:
# a new version at once), chosen (an existing topic the operator chose: a
# new version), new (a new topic, made when chosen), dropped (the answer
# chose nothing). ``asked``: written by the version before 2026-11-15 only.
# ``chosen_at``: when the topic was chosen (the latest chosen writes).
ENTRYPOINT_COMMAND_COLUMNS: tuple[str, ...] = (
    "id", "entrypoint_id", "project", "agent_id", "session_id", "turn", "at", "name", "how", "asked",
    "chosen_at",
)
# The question an #entrypoint asks the operator (entrypointask.py): one row
# per command; ``lines`` the numbered list shown, as JSON; ``state`` offered
# · question · unclear · chosen · dropped.
ENTRYPOINT_ASK_COLUMNS: tuple[str, ...] = (
    "id", "project", "agent_id", "command_turn", "rev", "offered_turn", "offered_at", "proposed", "lines",
    "state", "answered_turn", "answer", "chosen", "name", "made", "answered_at",
)
# Who wrote each version of an entry point's record: the chat (agent_id, or
# operator) and the command it answered.
ENTRYPOINT_VERSION_COLUMNS: tuple[str, ...] = ("id", "entrypoint_id", "n", "at", "agent_id", "command_id")
# Each change of an entry point's name: when, the old name and the new, who
# (a chat, or operator) and the #entrypoint whose answer gave it.
ENTRYPOINT_NAME_COLUMNS: tuple[str, ...] = ("id", "entrypoint_id", "at", "old", "new", "agent_id", "command_id")

# A commit linked to a task after the fact (MCP task_control, op commits): the agent's
# word, the same as a ``Task:`` line in the commit, for one it did not sign.
COMMIT_LINK_COLUMNS: tuple[str, ...] = ("id", "sha", "task_id", "agent_id", "at", "actor")

# The Publish page (publishlib.py): the operator's documents (a release
# note, a post …), each in numbered versions, and the cards placed into a
# version with the text as placed (edited there or not).
PUBLISH_DOC_COLUMNS: tuple[str, ...] = ("id", "project", "name", "created_at", "actor", "archived_at")
PUBLISH_VERSION_COLUMNS: tuple[str, ...] = ("id", "doc_id", "n", "at", "actor", "note")
PUBLISH_ITEM_COLUMNS: tuple[str, ...] = (
    "id", "doc_id", "version_n", "card_id", "text", "position", "at", "actor", "removed_at",
)
# What is attached to a card, stored as it was attached (the server finds
# nothing by itself): an image (target: its file under publish_images/), a
# link (the URL), a file (its copy under publish_files/; source: the path it
# was copied from; size in bytes), a task (tk_…), a note (nt_…) or a commit
# (target: the sha; source: the repository). By the operator on the page or
# by the agent (MCP publish_write).
PUBLISH_ATTACHMENT_COLUMNS: tuple[str, ...] = (
    "id", "card_id", "kind", "title", "target", "at", "actor", "removed_at", "source", "size",
)
# The operator's messages a card carries beyond the one that made it: a
# `#publish pu_… …` from any chat of the project (from_card empty), or a
# card merged into this one (from_card: the merged card, hidden while the
# row stands). The id of an appended message is the keep id of its turn.
PUBLISH_SOURCE_COLUMNS: tuple[str, ...] = (
    "id", "card_id", "from_card", "project", "agent_id", "session_id", "turn", "at", "text", "actor", "removed_at",
)
# Who wrote each version of a card's text and context (part: text | context).
PUBLISH_WRITE_COLUMNS: tuple[str, ...] = ("id", "card_id", "part", "n", "at", "actor", "note")

# Notes (notelib.py): what a note is for; each write a version (its text
# under note_details/<nt>/vNNN.md); its pictures; the operator's ticks,
# answers and copies, one row per act, the latest per item winning.
NOTE_KINDS: tuple[str, ...] = ("context", "paste", "review", "plan", "report", "actions")
NOTE_VERSION_COLUMNS: tuple[str, ...] = ("id", "note_id", "n", "at", "agent_id", "title", "kind", "words", "file")
NOTE_IMAGE_COLUMNS: tuple[str, ...] = (
    "id", "note_id", "file", "caption", "at", "agent_id", "width", "height", "removed_at",
)
# version: the note version the operator saw when acting (empty on rows written before it was kept).
NOTE_MARK_COLUMNS: tuple[str, ...] = ("id", "note_id", "item", "kind", "value", "at", "actor", "version")
NOTE_COMMENT_COLUMNS: tuple[str, ...] = ("id", "note_id", "item", "text", "at", "version", "section", "label")

TASK_AGENT_STATE_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "seq", "op_id", "at", "actor", "transition_kind",
    "agent_status", "agent_substage", "reason", "submission_id", "closed_submission_id",
    "note_id", "note_version", "reported_files_n",
    "owner_agent", "role", "ball", "waiting_on",
    "worktree", "branch", "sha", "next_step", "goal_check",
)

TASK_ASSESSMENT_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "seq", "op_id", "at", "actor", "actor_role",
    "changed_axes", "comment",
    "complexity", "complexity_by", "complexity_role",
    "clarity", "clarity_by", "clarity_role",
    "user_impact", "user_impact_by", "user_impact_role",
    "human_attention", "human_attention_by", "human_attention_role",
)

TASK_HANDOVER_ITEM_COLUMNS: tuple[str, ...] = (
    "event_id", "event_seq", "op_id", "item_id", "submission_id", "task_id",
    "note_id", "note_version", "position", "event_kind", "item_kind", "text",
    "resolution", "spawned_task_id", "return_key", "comment", "at", "actor",
)

TASK_ENTRY_COLUMNS: tuple[str, ...] = (
    "entry_id", "task_id", "seq", "op_id", "at", "actor", "actor_role",
    "entry_class", "kind", "stage", "ball", "status",
    "supersedes_entry_id", "superseded_by_entry_id", "batch_note_id",
    "headline", "body_md", "choices_json", "before_after_json", "evidence_json",
    "detail_requested_at",
)

#: Who works on a task, one row for each change. The newest row of an agent in a place is how it stands now.
TASK_PARTICIPANT_COLUMNS: tuple[str, ...] = (
    "id", "task_id", "seq", "op_id", "at", "agent_id", "slot", "role", "model", "effort",
    "substage", "worktree", "branch", "sha", "critic_round", "active",
)

TASK_ITEM_COMMENT_COLUMNS: tuple[str, ...] = (
    "comment_id", "task_id", "op_id", "at", "actor", "submission_id",
    "entry_id", "batch_note_id", "target_key", "target_label", "comment", "delivered",
)

CONTROL_CENTER_BATCH_COLUMNS: tuple[str, ...] = (
    "event_id", "batch_id", "note_id", "project", "op_id", "at", "actor",
    "stage", "human_attention", "title", "summary", "task_ids_json", "status",
)

# Every append-only ledger that is not a full Entity but still needs a
# typed view: (view name, csv file, columns).
LEDGERS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("publish_docs_mutual", "publish_docs.csv", PUBLISH_DOC_COLUMNS),
    ("publish_versions_mutual", "publish_versions.csv", PUBLISH_VERSION_COLUMNS),
    ("publish_items_mutual", "publish_items.csv", PUBLISH_ITEM_COLUMNS),
    ("publish_attachments_mutual", "publish_attachments.csv", PUBLISH_ATTACHMENT_COLUMNS),
    ("publish_sources_mutual", "publish_sources.csv", PUBLISH_SOURCE_COLUMNS),
    ("publish_writes_mutual", "publish_writes.csv", PUBLISH_WRITE_COLUMNS),
    ("entrypoint_ways_mutual", "entrypoint_ways.csv", ENTRYPOINT_WAY_COLUMNS),
    ("entrypoint_stops_mutual", "entrypoint_stops.csv", ENTRYPOINT_STOP_COLUMNS),
    ("entrypoint_shots_mutual", "entrypoint_shots.csv", ENTRYPOINT_SHOT_COLUMNS),
    ("task_topics_mutual", "task_topics.csv", TASK_TOPIC_COLUMNS),
    ("entrypoint_commands_mutual", "entrypoint_commands.csv", ENTRYPOINT_COMMAND_COLUMNS),
    ("entrypoint_versions_mutual", "entrypoint_versions.csv", ENTRYPOINT_VERSION_COLUMNS),
    ("cores_mutual", "cores.csv", CORE_COLUMNS),
    ("core_notes_mutual", "core_notes.csv", CORE_NOTE_COLUMNS),
    ("core_links_mutual", "core_links.csv", CORE_LINK_COLUMNS),
    ("core_events_mutual", "core_events.csv", CORE_EVENT_COLUMNS),
    ("task_events_mutual", "task_events.csv", TASK_EVENT_COLUMNS),
    ("commit_links_mutual", "commit_links.csv", COMMIT_LINK_COLUMNS),
    ("task_links_mutual", "task_links.csv", TASK_LINK_COLUMNS),
    ("agent_links_mutual", "agent_links.csv", AGENT_LINK_COLUMNS),
    ("agent_memberships_mutual", _membership_fold.LEDGER, AGENT_MEMBERSHIP_COLUMNS),
    ("task_notes_mutual", "task_notes.csv", TASK_NOTE_COLUMNS),
    ("task_evidence_mutual", "task_evidence.csv", TASK_EVIDENCE_COLUMNS),
    ("task_agent_state_mutual", "task_agent_state.csv", TASK_AGENT_STATE_COLUMNS),
    ("task_assessments_mutual", "task_assessments.csv", TASK_ASSESSMENT_COLUMNS),
    ("task_handover_items_mutual", "task_handover_items.csv", TASK_HANDOVER_ITEM_COLUMNS),
    ("task_entries_mutual", "task_entries.csv", TASK_ENTRY_COLUMNS),
    ("task_item_comments_mutual", "task_item_comments.csv", TASK_ITEM_COMMENT_COLUMNS),
    ("task_participants_mutual", "task_participants.csv", TASK_PARTICIPANT_COLUMNS),
    ("control_center_batches_mutual", "control_center_batches.csv", CONTROL_CENTER_BATCH_COLUMNS),
    ("docs_mutual", "docs.csv", DOC_COLUMNS),
    ("doc_items_mutual", "doc_items.csv", DOC_ITEM_COLUMNS),
    ("doc_versions_mutual", "doc_versions.csv", DOC_VERSION_COLUMNS),
    ("story_requests_mutual", "story_requests.csv", STORY_REQUEST_COLUMNS),
    ("story_images_mutual", "story_images.csv", STORY_IMAGE_COLUMNS),
    ("calendar_entries_mutual", "calendar_entries.csv", CALENDAR_ENTRY_COLUMNS),
    ("milestones_mutual", "milestones.csv", MILESTONE_COLUMNS),
    ("milestone_tasks_mutual", "milestone_tasks.csv", MILESTONE_TASK_COLUMNS),
    ("note_versions_mutual", "note_versions.csv", NOTE_VERSION_COLUMNS),
    ("note_images_mutual", "note_images.csv", NOTE_IMAGE_COLUMNS),
    ("note_marks_mutual", "note_marks.csv", NOTE_MARK_COLUMNS),
    ("note_comments_mutual", "note_comments.csv", NOTE_COMMENT_COLUMNS),
)

#: Files the server and git name themselves. Any other name is kept as its kind only.
KNOWN_FILES = frozenset({
    *(e.csv for e in ENTITIES.values()), *(name for _, name, _ in LEDGERS), _membership_fold.LEDGER, "scans.csv",
    "sp.sqlite", "sp.sqlite-wal", "sp.sqlite-shm", "monitor.sqlite", "monitor.sqlite-wal", "monitor.sqlite-shm",
    "meta.json", "chat.md", "turns.jsonl", "work.jsonl", "usage.jsonl", "facts.jsonl", "skills.jsonl",
    "quote-index.jsonl", _QUOTE_SPANS_FILE, "limits.jsonl", "log.csv", "programs.csv", "state.json", "sudo.json", "sp-mirror.json",
    "delivery", "task_domain", "capture-stamps", ".message-restore", ".message-restore.gate", ".log.csv.append.tmp",
    "FETCH_HEAD", "HEAD", "packed-refs", "index", "config", "maintenance",
})
#: The lock files whose names hold an id, and what they are called without it: of a terminal's input and
#: deliveries, of a program, and of a chat, which is named by its agent.
LOCK_KINDS = (
    (r"^input-t.*\.lock$", "input-t*.lock"), (r"^deliver-t.*\.lock$", "deliver-t*.lock"), (r"^prog-.*\.lock$", "prog-*.lock"),
    (rf"^({_ANY_AGENT_PREFIX})-.*\.lock$", "chat-*.lock"),
)
