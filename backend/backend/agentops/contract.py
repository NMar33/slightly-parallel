"""Shared wire and storage vocabulary. Timestamps are offset ISO 8601.

Agent, Session and Membership are projections of SP, never local records.
Use model_dump(mode="json") for snapshots and model_validate for reads.
"""
from typing import Literal
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, PositiveInt, StrictInt, field_validator, model_validator

from .. import app_settings, clocktime, membership_fold, msgledger
from . import reasons


class Check(StrEnum):
    PASS = "pass"
    ANSWER = "answer"
    FINDINGS = "findings"
    PENDING = "pending"
    UNKNOWN = "unknown"


class ErrorCode(StrEnum):
    FORBIDDEN = "forbidden"
    NO_MEMBERSHIP = "no_membership"
    VERSION_CONFLICT = "version_conflict"
    OCCUPIED = "occupied"
    CLI_UNAVAILABLE = "cli_unavailable"
    STALE_ATTEMPT = "stale_attempt"
    TEAM_STOPPED = "team_stopped"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    REQUEST_CONFLICT = "request_conflict"


class LaunchFailure(StrEnum):
    INVALID_WORKSPACE = "invalid_workspace"
    WORKSPACE_FAILED = "workspace_failed"
    IDENTITY_UNCONFIRMED = "identity_unconfirmed"
    DELIVERY_FAILED = "delivery_failed"


Operation = Literal[
    "ops_read", "ops_graph", "ops_config", "ops_access", "ops_spawn", "ops_work",
    "ops_request", "ops_result", "ops_replace", "ops_team", "ops_resource",
    "ops_intent",
]
Start = Literal["go", "wait"]
Delivery = Literal["soft", "normal", "hard"]
# Why an assignment changed when its message arrived. It alters nothing its agent decides on.
DELIVERED = "delivered"
# What a subscription can wait for: one request's end, or every required review passing on one revision.
SubscriptionEvent = Literal["completed", "escalated", "checks_passed"]
# An assignment its agent has been told about, or will be, and has not accepted.
UNTAKEN = ("sent", "delivered")
ENDED = ("completed", "cancelled")  # An assignment nobody works on any more.
WorkspaceType = Literal["project", "worktree", "directory", "existing"]
WorkspaceState = Literal["present", "changed", "missing", "unknown"]
Mode = Literal["new", "fork", "inherit"]
Action = Literal[
    "graph", "spawn", "delegate", "redelegate", "catalog",
    "create_resource", "transfer", "connect", "hard",
]
PERMISSION_GROUPS: tuple[tuple[Action, ...], ...] = (
    ("graph", "spawn"),
    ("create_resource", "transfer"),
    ("catalog", "delegate"),
    ("hard",),
)
COORDINATOR_ACTIONS: tuple[Action, ...] = tuple(action for group in PERMISSION_GROUPS for action in group)
LEGACY_DEAD_ACTIONS = frozenset({"manage", "cli_answer"})
Fields = dict[str, JsonValue]


def timestamp() -> str:
    return clocktime.now().isoformat()


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Command(Model):
    project: str
    request_id: str
    expected_version: PositiveInt | None = None


class Replacement(Model):
    successor_name: str | None = None
    successor_id: str | None
    at: AwareDatetime


class Agent(Model):
    active_member: bool = False
    replacement: Replacement | None = None
    agent_id: str
    session_ref: str
    home: str
    name: str | None = None


class AffectedTeam(Model):
    team_id: str
    name: str
    project: str


class Session(Model):
    session_id: str
    agent_id: str | None
    cli: str
    model: str | None = None
    cwd: str | None = None
    working_project: str | None = None
    last_write_project: str | None = None
    last_write_at: AwareDatetime | None = None
    last_write_source: Literal["capture"] | None = None
    affected_teams: list[AffectedTeam] | None = None


class Membership(Model):
    agent_id: str
    project: str
    level: StrictInt

    @field_validator("level")
    @classmethod
    def supported_level(cls, value: int) -> int:
        if value not in membership_fold.LEVELS:
            raise ValueError("Unknown SP task level")
        return value


def _refuse(self, *_args, **_kwargs):
    raise TypeError("A record of the journal is shared by its readers. Change a copy, and write it with store.edit")


class FrozenList(list):
    append = extend = insert = remove = pop = clear = sort = reverse = _refuse
    __setitem__ = __delitem__ = __iadd__ = __imul__ = _refuse

    def __reduce_ex__(self, _):
        return list, (list(self),)      # A deep copy is the caller's own, and may change.


class FrozenDict(dict):
    update = pop = popitem = clear = setdefault = _refuse
    __setitem__ = __delitem__ = __ior__ = _refuse

    def __reduce_ex__(self, _):
        return dict, (dict(self),)


def frozen(value):
    """The same value whose lists and mappings refuse a change in place. pydantic's frozen stops at the fields."""
    if isinstance(value, BaseModel):
        for name in type(value).model_fields:
            old = getattr(value, name)
            if (new := frozen(old)) is not old:
                object.__setattr__(value, name, new)      # Past pydantic's own refusal: nobody has the record yet.
        return value
    if isinstance(value, list):
        return FrozenList(map(frozen, value))
    if isinstance(value, dict):
        return FrozenDict((key, frozen(inner)) for key, inner in value.items())
    return value


class Record(Model):
    id: str
    version: PositiveInt = 1


Zone = Literal["green", "yellow", "red"]


class ContextPolicy(Model):
    """Tokens of context: below ``green`` all is well, from ``red`` on the chat should be compacted or replaced."""
    green: StrictInt = Field(default=400_000, gt=0)
    red: StrictInt = Field(default=700_000, gt=0)

    @model_validator(mode="after")
    def in_order(self):
        if self.green >= self.red:
            raise ValueError("The green bound must be below the red one")
        return self


class ModelSettings(Record):
    model_defaults: Fields = {}

    @field_validator("model_defaults")
    @classmethod
    def choices(cls, values):
        if values.keys() - {"cli", "model", "reasoning", "tier"}:
            raise ValueError("Unknown model setting")
        if any(not isinstance(v, (str, bool, int)) for v in values.values()):
            raise ValueError("Model settings must be scalar")
        for key in ("model", "tier", "cli"):
            if key in values and (not isinstance(values[key], str)
                                  or values[key] and not app_settings.MODEL_NAME.fullmatch(values[key])):
                raise ValueError("Invalid model, tier or CLI name")
        if values.get("model") and values.get("tier"):
            raise ValueError("Select a model or a tier")
        return values


class ProjectSettings(ModelSettings):
    context_policy: ContextPolicy | None = None
    tiers: dict[str, dict[str, str | StrictInt | bool]] = {}

    @field_validator("tiers")
    @classmethod
    def tier_options(cls, values):
        for name, option in values.items():
            if (not app_settings.MODEL_NAME.fullmatch(name) or option.keys() - {"cli", "model", "reasoning"}
                    or not all(isinstance(option.get(k), str) and app_settings.MODEL_NAME.fullmatch(option[k])
                               for k in ("cli", "model"))):
                raise ValueError("A named tier needs CLI and model")
        return values

    project: str
    registry: bool = False
    create_roots: list[str] = []
    scan_roots: list[str] = []
    scan_interval_minutes: StrictInt = Field(default=60, ge=0)
    escalation_minutes: StrictInt = Field(default=60, gt=0)
    base: str | None = None
    branch_template: str | None = None
    path_template: str | None = None

    @property
    def scan_active(self) -> bool:
        return self.registry and bool(self.scan_roots) and self.scan_interval_minutes > 0


class View(Record):
    session_id: str
    project: str
    window_id: str
    group: str | None = None
    team_id: str | None = None
    source_view_id: str | None = None


class Team(ModelSettings):
    name: str
    projects: list[str]
    status: Literal["active", "paused", "archived"] = "active"
    language: str | None = None
    context_policy: ContextPolicy | None = None     # None: the project's.


class Hub(Record):
    team_id: str
    name: str
    purpose: str
    manager_id: str | None = None
    role_ids: list[str] = []
    inbound: list[str] = []
    context_policy: ContextPolicy | None = None     # None: the team's.
    argv: list[str] | None = None       # The command of a place that a program holds: check_bot.py.
    timeout_s: PositiveInt | None = None


class Participation(Record):
    session_ref: str | None = None
    hub_id: str
    agent_id: str
    joined_at: AwareDatetime
    left_at: AwareDatetime | None = None
    availability: Literal["available", "busy", "exhausted", "unknown"] = "available"
    capacity: PositiveInt = 1
    idle_since: AwareDatetime | None = None
    workspace_id: str | None = None


class Role(Record):
    name: str
    fields: Fields = {}


class AgentRole(Record):
    agent_id: str
    session_ref: str
    role_id: str
    role_version: PositiveInt = 1
    overrides: Fields = {}


class Scope(Model):
    projects: list[str]
    team_ids: list[str] | None = None
    role_ids: list[str] | None = None
    models: list[str] | None = None
    limits: dict[str, int] = {}

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_fields(cls, data):
        if isinstance(data, dict) and "answer_classes" in data:
            return {k: v for k, v in data.items() if k != "answer_classes"}
        return data


class Grant(Record):
    session_ref: str | None = None
    agent_id: str
    issuer: str
    scope: Scope
    actions: list[Action]
    delegable: list[Action] = []
    parent_id: str | None = None
    participation_id: str | None = None
    expires_at: AwareDatetime | None = None
    revoked_at: AwareDatetime | None = None

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_actions(cls, data):
        if isinstance(data, dict) and data.get("id") != "preview":
            updated = None
            for field in ("actions", "delegable"):
                if isinstance(data.get(field), list) and any(a in LEGACY_DEAD_ACTIONS for a in data[field]):
                    updated = dict(data) if updated is None else updated
                    updated[field] = [a for a in data[field] if a not in LEGACY_DEAD_ACTIONS]
            if updated is not None:
                return updated
        return data


class ConnectionType(Record):
    project: str | None = None
    purpose: str
    sender_instruction: str
    receiver_instruction: str
    trigger: Literal["manual", "ready"]
    expected_result: str
    max_rounds: PositiveInt | None = None
    escalation_hub_id: str | None = None


class Connection(Record):
    from_hub: str
    to_hub: str
    type_id: str
    type_version: PositiveInt
    enabled: bool = True


class Address(Model):
    kind: Literal["agent", "hub"]
    id: str


class Subscription(Record):
    recipient: Address
    events: list[str]
    scope: Scope
    delivery: Delivery = "soft"
    enabled: bool = True


class Launch(Record):
    request_id: str
    project: str
    team_id: str
    initiator: str
    defaults: Fields = {}


class Item(Record):
    launch_id: str
    name: str
    hub_id: str | None = None
    retry: bool = False
    key: str
    parameters: Fields
    coordinator_id: str
    mode: Mode
    start: Start
    stage: Literal["planned", "preparing", "starting", "connected", "ready", "failed"]
    last_stage: str | None = None
    failed_step: str | None = None
    failure: LaunchFailure | None = None
    assignment_id: str | None = None
    session_ref: str | None = None
    delivery_status: Literal["pending", "delivered", "failed"] | None = None
    delivery_error: LaunchFailure | None = None
    workspace_id: str | None = None
    resource_ids: list[str] = []
    agent_id: str | None = None
    session_id: str | None = None
    participation_id: str | None = None
    inherit: Literal["inherited", "empty", "denied", "unknown"] | None = None
    reason: str | None = None
    error: ErrorCode | None = None
    reconciliation: str | None = None


class Code(Model):
    kind: Literal["code"] = "code"
    repository: str
    sha: str


class Note(Model):
    kind: Literal["note"] = "note"
    note_id: str
    version: PositiveInt


class Result(Model):
    kind: Literal["result"] = "result"
    result_id: str


Revision = Code | Note | Result


class Work(Record):
    project: str
    goal: str
    task_id: str | None = None
    revision: Revision | None = None
    required_hubs: list[str] | None = None
    status: Literal["open", "completed", "cancelled"] = "open"


class Assignment(Record):
    work_id: str
    participation_id: str
    start: Start
    status: Literal["sent", "delivered", "accepted", "started", "waiting", "completed", "cancelled"]
    accepted_at: AwareDatetime | None = None
    go_at: AwareDatetime | None = None
    started_at: AwareDatetime | None = None
    waiting_for: Address | None = None
    reason: str | None = None
    result: str | None = None


class Request(Record):
    work_id: str
    assignment_id: str
    from_hub: str
    to_hub: str
    author: str
    rules: ConnectionType
    revision: Revision
    connection_id: str | None = None
    round: PositiveInt | None = None
    status: Literal["queued", "assigned", "handover", "completed", "cancelled", "replaced", "escalated"]
    replacement_id: str | None = None
    reason: str | None = None
    passport: Fields | None = None      # The commit as it was submitted with a message: team_messages.py.
    note: str | None = None


class Attempt(Record):
    request_id: str
    executor: str
    round: PositiveInt
    revision: Revision
    assigned_at: AwareDatetime
    status: Literal["reserved", "delivered", "accepted", "started", "waiting", "closed"]
    message_id: str | None = None
    closed_at: AwareDatetime | None = None
    outcome: str | None = None
    evidence: str | None = None
    findings: list[str] = []
    late_results: list[Fields] = []


class Workspace(Record):
    workspace_type: WorkspaceType | None = None
    project: str
    directory: str
    writer_id: str | None = None
    owned: list[str] = []
    shared: list[str] = []
    repository: str | None = None
    ref: str | None = None
    base_sha: str | None = None
    temporary: bool = False


ScanKind = Literal["branch", "worktree", "directory"]
SCAN_STATUSES = ("ok", "partial", "error", "not_run")
MISSING = "missing"


class ScanCandidate(Model):
    kind: ScanKind
    address: str
    repository: str | None = None
    released_at: AwareDatetime | None = None


class ScanNotice(Model):
    recipients: list[str] = Field(min_length=1)
    missing: StrictInt = Field(ge=0)
    found: StrictInt = Field(ge=0)
    unregistered: StrictInt = Field(ge=0)

    @model_validator(mode="after")
    def check_notice(self):
        if (not all(key.strip() for key in self.recipients) or len(set(self.recipients)) != len(self.recipients)
                or not (self.missing or self.found or self.unregistered)):
            raise ValueError("A scan notice requires distinct recipients and new discrepancies")
        return self


LIVE_STATUSES = frozenset({"active", "review"})


class Resource(Record):
    ref: str | None = None
    project: str
    repository: str | None = None
    kind: Literal[ScanKind, "environment"]
    address: str
    purpose: str
    creator: str | None
    owner: str | None
    created_at: AwareDatetime
    expires_at: AwareDatetime | None = None
    # Reserved for legacy records. New scan candidates live on Observation.candidates.
    status: Literal["candidate", "active", "review", "released"]
    work_ids: list[str] = []
    discrepancy: str | None = None
    notification_key: str | None = None


class Use(Record):
    resource_id: str
    agent_id: str
    workspace_id: str | None = None
    ended_at: AwareDatetime | None = None


class Intent(Record):
    parent_id: str
    work: str
    purpose: str
    role: str
    round: PositiveInt
    count: PositiveInt = 1
    model: str | None = None


class Observation(Record):
    source: Literal["cli", "parent", "timer", "unknown"]
    at: AwareDatetime
    fact: str
    intent_id: str | None = None
    external_id: str | None = None
    notification_key: str | None = None
    candidates: list[ScanCandidate] | None = None
    scan_notice: ScanNotice | None = None
    outgoing: dict[str, str] | None = None     # A message this command owes: sender, recipient, project, text.

    @model_validator(mode="after")
    def check_scan(self):
        if self.candidates is not None or self.scan_notice is not None:
            prefix, _, rest = self.fact.partition(":")
            status, _, count = rest.partition(":")
            if (self.source != "timer" or not self.external_id or self.intent_id is not None
                    or prefix != "scan" or status not in SCAN_STATUSES or not count.isdecimal()):
                raise ValueError("Scan data requires a project scan observation")
        return self


class Event(Model):
    cursor: int
    id: str
    object_id: str
    version: PositiveInt
    actor: str
    at: AwareDatetime
    reason: str


class Effect(Record):
    object_id: str
    operation: str
    status: Literal["pending", "claimed", "reconcile", "done", "cancelled"] = "pending"
    lease_owner: str | None = None
    lease_until: AwareDatetime | None = None
    result_id: str | None = None


PREFIXES: dict[type[Model], str] = {
    ProjectSettings: "aops_", View: "aov_", Team: "aot_", Hub: "aoh_", Participation: "aop_",
    Role: "aor_", AgentRole: "aoar_", Grant: "aog_", ConnectionType: "aoct_",
    Connection: "aoc_", Subscription: "aos_", Launch: "aol_", Item: "aoi_",
    Work: "aow_", Assignment: "aoa_", Request: "aoq_", Attempt: "aoat_",
    Workspace: "aows_", Resource: "aors_", Use: "aou_", Intent: "aoin_",
    Observation: "aoob_", Event: "aoe_", Effect: "aof_",
}


def new_id(kind: type[Model], taken: set[str]) -> str:
    return msgledger.new_id(taken, prefix=PREFIXES[kind])


class Block(Model):
    code: ErrorCode
    reason: str
    next_step: str | None = None
    reason_code: str | None = None
    reason_args: dict[str, str] = {}
    next_step_code: str | None = None
    next_step_args: dict[str, str] = {}

    @model_validator(mode="before")
    @classmethod
    def name_reason(cls, data):
        if not isinstance(data, dict):
            return data
        return reasons.of(data.get("reason"), data.get("next_step")) | data


class Actions(Model):
    allowed: list[str] = []
    blocked: dict[str, Block] = {}


class State(Model):
    status: str
    source: Literal["agent", "cli", "timer", "server"]
    at: AwareDatetime


class Conflict(Model):
    version: PositiveInt
    changed: list[str]


class AccessPreview(Model):
    effective: Fields
    sources: dict[str, Literal["role", "agent"]]
    grants: list[Grant]
    dependent_ids: list[str]


class Snapshot(Model):
    """Only authorized projections. For a hidden terminal return the visible
    hub and blocked action on its ID, omitting the agent, session and state.
    """
    project: str
    team_mode: bool = False
    clis: list[str] = Field(default=[], description="CLIs a launch accepts on this computer")
    registry: bool = False
    team_id: str | None = None
    version: PositiveInt
    cursor: int
    objects: list[Fields] = []
    agents: list[Agent] = []
    sessions: list[Session] = []
    actions: dict[str, Actions] = {}
    states: dict[str, State] = {}
    scan: Fields | None = None
    mode_enabled: Fields | None = None


_PRIVATE = {Observation: {"scan_notice", "outgoing"}, Item: {"parameters": {"directory_identity", "terminal_identity"}}}


def public(record: Record) -> Fields:
    """Keep internal delivery and directory checks out of API records."""
    return record.model_dump(mode="json", exclude=_PRIVATE.get(type(record)))
