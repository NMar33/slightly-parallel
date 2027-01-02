/**
 * The four-dimensional kanban contract:
 *   1D · Stage & fractal substage (To do · Doing · Review · Done)
 *   2D · Layer (My board ↔ Agent board, linked by the second-layer dot)
 *   3D · Queue priority (P1 · P2 · P3, pure execution order)
 *   4D · Human attention (internal · may_need · critical)
 *
 * Pure domain types and derivations with soft fallbacks so the board works
 * seamlessly both before and after backend task-ledger enrichment is present.
 */

import { t } from '../../../i18n/scope/project'
import { persistPref } from '../../../lib/uiPrefs'

export type TaskOrigin = 'human' | 'agent'
export type QueuePriority = 'p1' | 'p2' | 'p3'
export type HumanAttention = 'internal' | 'may_need' | 'critical'

export type AgentMacroStatus = 'todo' | 'doing' | 'review' | 'done' | 'parked'
/** The three stages of Review, the same words as the Control Center's columns. */
export type ReviewStage = 'to_launch' | 'doing_blocked' | 'to_accept'

export type AgentSubstage =
  | ''
  | 'working' | 'verifying' | 'integrating'
  | ReviewStage
  // Read only: what a server before the three stages still answers.
  | 'clarify' | 'inspect' | 'ready_to_close'

export type AgentRole = '' | 'coordinating' | 'working' | 'reviewing' | 'integrating' | 'handed_over' | 'parallel'
export type BallOwner = '' | 'agent' | 'operator' | 'critic' | 'ci' | 'date'

export interface TaskAgentStateView {
  seq: number
  agent_status: AgentMacroStatus
  agent_substage: AgentSubstage
  transition_kind:
    | 'claim' | 'move' | 'ask_human' | 'report_done' | 'takeover'
    | 'launch_verdict' | 'accept_verdict' | 'send_back' | 'auto_close_internal' | 'undo_verdict'
  reason: string
  owner_agent: string
  role: AgentRole
  ball: BallOwner
  waiting_on: string
  worktree: string
  branch: string
  sha: string
  next_step: string
  goal_check: string
  submission_id: string
  note_id: string
  note_version: number
  at: string
}

export interface TaskAssessmentView {
  seq: number
  complexity: '' | 'simple' | 'complex'
  complexity_by: string
  clarity: '' | 'clear' | 'needs_answer' | 'ambiguous'
  clarity_by: string
  user_impact: '' | 'internal' | 'user_facing'
  user_impact_by: string
  human_attention: '' | HumanAttention
  human_attention_by: string
}

export interface AutoComplexityView {
  level: 'normal' | 'complex'
  returns_n: number
  critic_rounds_n: number
  files_touched_n: number
  git_unavailable: boolean
}

export interface HandoverItemView {
  item_id: string
  submission_id: string
  position: number
  item_kind: 'question' | 'leftover'
  text: string
  status: 'open' | 'resolved' | 'undone'
  resolution: '' | 'answered' | 'none' | 'new_task' | 'think_task'
  spawned_task_id: string
  comment: string
}

/** The children of a task (`part_of`), counted by the server. */
export interface SubtasksSummaryView { total: number; done: number; active: number }

/** An agent on the task: its place in the team, what it does now and where. */
export interface TaskParticipantView {
  agent_id: string
  slot: string
  role: string
  model?: string
  effort?: string
  substage: string
  worktree?: string
  branch?: string
  sha?: string
  critic_round?: number
  /** False once the agent left the task: the server may keep it in the list. */
  active: boolean
  updated_at?: string
}

/** Who works on a task and where it belongs. Absent from a server that does not send it yet. */
export type TaskTeamFields = {
  /** The parent task, '' for none. */
  part_of?: string
  subtasks_summary?: SubtasksSummaryView | null
  participants?: TaskParticipantView[] | null
}

export type BoardLayer = 'my' | 'agent'
export type OriginFilter = 'all' | 'human' | 'agent'
export type TodoAxis = 'queue' | 'readiness'
export type TodoReadiness = 'ready' | 'needs_answer' | 'think'
export type DoingSubstage = 'working' | 'verifying' | 'integrating'

export type FourDTaskEnrichment = TaskTeamFields & {
  origin?: '' | TaskOrigin
  effective_origin?: TaskOrigin
  priority_queue?: QueuePriority
  effective_human_attention?: HumanAttention
  auto_complexity?: AutoComplexityView | null
  agent_state?: TaskAgentStateView | null
  assessment?: TaskAssessmentView | null
  open_items?: HandoverItemView[]
}

export type FourDTaskFields = FourDTaskEnrichment & {
  id: string
  status?: string
  priority?: string
  archived_at?: string
  think_at?: string
  easy_at?: string
  agent_done_at?: string
  agent_done_by?: string
  stack_id?: string
  position?: string | number
}

const OWNER_SHORT_MAX_CHARS = 12
const CRITICAL_CRITIC_ROUNDS = 3
const CRITICAL_RETURNS = 2
const SHA_CHARS = 9
/** A caption names up to this many agents; a larger team is its first one and a count. */
const TEAM_NAMED_MAX = 2

function normKey(raw: unknown): string {
  const key = String(raw ?? '').trim().toLowerCase()
  return key === '' ? 'unclassified' : key
}

function pendingLegacyHandover(task: FourDTaskFields): boolean {
  const who = String(task.agent_done_by ?? '').trim()
  const st = normKey(task.status)
  return !task.archived_at && st !== 'done' && st !== 'done-archived'
    && who !== '' && !['operator', 'stack', 'resurface'].includes(who)
}

/** Canonical origin with soft fallback before backend enrichment lands. */
export function effectiveOriginOf(task: FourDTaskFields): TaskOrigin {
  if (task.effective_origin === 'human' || task.effective_origin === 'agent') return task.effective_origin
  if (task.origin === 'human' || task.origin === 'agent') return task.origin
  return normKey(task.status) === 'agent' ? 'agent' : 'human'
}

/** Canonical P1 · P2 · P3 queue priority, mapping legacy high/med/low and next/backlog. */
export function queuePriorityOf(task: FourDTaskFields): QueuePriority {
  if (task.priority_queue === 'p1' || task.priority_queue === 'p2' || task.priority_queue === 'p3') {
    return task.priority_queue
  }
  const raw = String(task.priority ?? '').trim().toLowerCase()
  if (raw === 'p1' || raw === 'high') return 'p1'
  if (raw === 'p3' || raw === 'low') return 'p3'
  if (raw === 'p2' || raw === 'med' || raw === 'medium') return 'p2'
  const st = normKey(task.status)
  if (st === 'next') return 'p1'
  if (st === 'backlog') return 'p3'
  return 'p2'
}

export function queuePriorityRank(task: FourDTaskFields): number {
  const q = queuePriorityOf(task)
  return q === 'p1' ? 0 : q === 'p2' ? 1 : 2
}

export function hasOpenQuestions(task: FourDTaskFields): boolean {
  return (task.open_items ?? []).some((item) => item.status === 'open' && item.item_kind === 'question')
}

export function hasOpenLeftovers(task: FourDTaskFields): boolean {
  return (task.open_items ?? []).some((item) => item.status === 'open' && item.item_kind === 'leftover')
}

/** 4th dimension: internal · may_need · critical, respecting the human-origin floor. */
export function effectiveAttentionOf(task: FourDTaskFields): HumanAttention {
  if (
    task.effective_human_attention === 'internal'
    || task.effective_human_attention === 'may_need'
    || task.effective_human_attention === 'critical'
  ) {
    return task.effective_human_attention
  }
  const origin = effectiveOriginOf(task)
  const assessed = task.assessment?.human_attention
  // The number of files touched says how large a task is, not that it needs the operator.
  if (
    assessed === 'critical'
    || Boolean(task.think_at)
    || (task.auto_complexity?.critic_rounds_n ?? 0) >= CRITICAL_CRITIC_ROUNDS
    || (task.auto_complexity?.returns_n ?? 0) >= CRITICAL_RETURNS
  ) {
    return 'critical'
  }
  if (assessed === 'may_need') return 'may_need'
  if (origin === 'human' && !task.easy_at) return 'may_need'
  if (assessed === 'internal') return 'internal'
  if (hasOpenQuestions(task) || task.agent_state?.ball === 'operator') return 'may_need'
  // Pre-migration `#task` rows in `status === 'agent'` without `agent_state` or
  // `effective_human_attention` stay visible in From agents as `may_need`.
  if (!task.agent_state && normKey(task.status) === 'agent' && !task.origin && !task.effective_origin) {
    return 'may_need'
  }
  return 'internal'
}

/** Axis B inside `To do`: Ready · Needs answer · Think. */
export function todoReadinessOf(task: FourDTaskFields): TodoReadiness {
  if (task.think_at) return 'think'
  const clarity = task.assessment?.clarity
  if (
    clarity === 'needs_answer'
    || clarity === 'ambiguous'
    || hasOpenQuestions(task)
    || task.agent_state?.ball === 'operator'
  ) {
    return 'needs_answer'
  }
  return 'ready'
}

export function doingSubstageOf(task: FourDTaskFields): DoingSubstage {
  const sub = task.agent_state?.agent_substage
  if (sub === 'verifying' || sub === 'integrating') return sub
  return 'working'
}

/** A stored Review substage as one of the three stages; the old names are read as their new ones. */
export function normalizeReviewStage(raw: unknown): ReviewStage | null {
  const sub = String(raw ?? '').trim().toLowerCase()
  if (sub === 'to_launch' || sub === 'doing_blocked' || sub === 'to_accept') return sub
  if (sub === 'clarify') return 'to_launch'
  if (sub === 'inspect' || sub === 'ready_to_close') return 'to_accept'
  return null
}

/** Where a card in Review goes next: into work, back into work, or to Done. */
export function reviewStageOf(task: FourDTaskFields): ReviewStage {
  const stored = normalizeReviewStage(task.agent_state?.agent_substage)
  if (stored) return stored
  // No substage: a reported task waits to be accepted, anything else has not started.
  if (String(task.agent_done_at ?? '').trim() || task.agent_state?.transition_kind === 'report_done') {
    return 'to_accept'
  }
  return 'to_launch'
}

/** A finished delivery with nothing to decide: not critical, no open question or leftover. */
export function isCleanAccept(task: FourDTaskFields): boolean {
  return reviewStageOf(task) === 'to_accept'
    && effectiveAttentionOf(task) !== 'critical'
    && !hasOpenQuestions(task)
    && !hasOpenLeftovers(task)
}

const ATTENTION_RANK: Record<HumanAttention, number> = { critical: 0, may_need: 1, internal: 2 }

export function attentionRank(task: FourDTaskFields): number {
  return ATTENTION_RANK[effectiveAttentionOf(task)]
}

/** Critical first, then May need attention, then Internal; the order inside each stays as given. */
export function sortByAttention<T extends FourDTaskFields>(items: T[]): T[] {
  return items
    .map((item, index) => ({ item, index, rank: attentionRank(item) }))
    .sort((a, b) => a.rank - b.rank || a.index - b.index)
    .map((row) => row.item)
}

/**
 * The stage a card takes when it is dropped on the whole Review column: it
 * keeps its stage inside Review, a card that was being worked on is blocked
 * (or delivered, once reported), and a card that had not started is to launch.
 */
export function reviewStageForDrop(task: FourDTaskFields): ReviewStage {
  const from = agentMacroStageOf(task)
  if (from === 'review') return reviewStageOf(task)
  if (String(task.agent_done_at ?? '').trim()) return 'to_accept'
  return from === 'doing' ? 'doing_blocked' : 'to_launch'
}

/** Macro column on My board (`null` when an internal agent card stays off My board). */
export function myMacroStageOf(task: FourDTaskFields): string | null {
  if (effectiveOriginOf(task) === 'agent' && effectiveAttentionOf(task) === 'internal') {
    return null
  }
  const st = normKey(task.status)
  if (st === 'todo' || st === 'next' || st === 'backlog') return 'todo'
  if (st === 'agent') return 'agent'
  if (st === 'parked') return 'parked'
  if (st === 'doing') return 'doing'
  if (st === 'review') return 'review'
  if (st === 'review-later') return 'review-later'
  if (st === 'done') return 'done'
  if (st === 'done-archived') return 'done-archived'
  return 'unclassified'
}

/** Macro column on Agent board (`todo · doing · review · done · parked · unclassified`). */
export function agentMacroStageOf(task: FourDTaskFields): string {
  const ast = task.agent_state?.agent_status
  if (ast === 'todo' || ast === 'doing' || ast === 'review' || ast === 'done' || ast === 'parked') {
    return ast
  }
  const st = normKey(task.status)
  if (st === 'todo' || st === 'next' || st === 'backlog' || st === 'agent') return 'todo'
  if (st === 'parked') return 'parked'
  if (st === 'doing') return pendingLegacyHandover(task) ? 'review' : 'doing'
  if (st === 'review' || st === 'review-later') return 'review'
  if (st === 'done' || st === 'done-archived') return 'done'
  return 'unclassified'
}

/* ---------------------------------------------------------------------------
 * Second-layer dot & mono owner·role badge (Operator choice 2 · 1)
 * Palette uses tokens.css variables only (no green/red/yellow/orange/cyan/magenta).
 * ------------------------------------------------------------------------- */

export type LayerDotTone = 'silver' | 'indigo' | 'lavender' | 'lilac-rose' | 'teal'

export const LAYER_DOT_COLORS: Record<LayerDotTone, string> = {
  silver: 'var(--status-neutral)',
  indigo: 'var(--group)',
  lavender: 'var(--heat-ratio)',
  'lilac-rose': 'color-mix(in oklab, var(--core-experiment) 72%, var(--status-purple))',
  teal: 'var(--brand)',
}

export interface SecondLayerMark {
  tone: LayerDotTone
  color: string
  /** Short `{short_owner} · {role}` mono caption shown only while actively in `doing`. */
  mono: string
  tooltip: string
}

export function shortOwner(owner: string): string {
  const trimmed = owner.trim()
  if (!trimmed) return ''
  const match = /^([a-z]+)-([0-9a-f]{4})[0-9a-f]{3,}$/i.exec(trimmed)
  if (match) return `${match[1]}-${match[2]}`
  return trimmed.length > OWNER_SHORT_MAX_CHARS ? trimmed.slice(0, OWNER_SHORT_MAX_CHARS) : trimmed
}

/** The agents on the task now. */
export const activeParticipants = (task: TaskTeamFields): TaskParticipantView[] =>
  (task.participants ?? []).filter((p) => p.active)

/** The stored owner, or '' once the team's list says that agent left the task. */
export function ownerNow(task: TaskTeamFields, owner: string): string {
  const places = (task.participants ?? []).filter((p) => p.agent_id === owner)
  return places.length && !places.some((p) => p.active) ? '' : owner
}

/** The subtasks' progress, or null for a task without any. */
export const subtasksOf = (task: TaskTeamFields): SubtasksSummaryView | null =>
  (task.subtasks_summary && task.subtasks_summary.total > 0 ? task.subtasks_summary : null)

export const shortSha = (sha: string | undefined): string => (sha ?? '').slice(0, SHA_CHARS)

export const participantName = (p: TaskParticipantView): string => p.slot?.trim() || shortOwner(p.agent_id)

/** "backend + frontend · R2"; a team of more than two is "backend +3". '' with nobody on the task. */
export function teamCaption(task: TaskTeamFields): string {
  const team = activeParticipants(task)
  const names = team.map(participantName)
  const who = names.length > TEAM_NAMED_MAX ? `${names[0]} +${names.length - 1}` : names.join(' + ')
  const round = Math.max(0, ...team.map((p) => p.critic_round ?? 0))
  return [who, who && round > 0 ? `R${round}` : ''].filter(Boolean).join(' · ')
}

/** One agent in one line: "frontend (cc-91ea): working · verifying · feat/x @ 1a2b3c4d5 · R2". */
export function participantLine(p: TaskParticipantView): string {
  const short = shortOwner(p.agent_id)
  const name = participantName(p)
  const where = [p.branch, shortSha(p.sha)].filter(Boolean).join(' @ ')
  const facts = [p.role, p.substage === p.role ? '' : p.substage, where, p.critic_round ? `R${p.critic_round}` : '']
  return `${name === short ? name : `${name} (${short})`}: ${facts.filter(Boolean).join(' · ')}`
}

function buildAgentTooltip(st: TaskAgentStateView, task: TaskTeamFields): string {
  const lines: string[] = []
  const stage = st.agent_substage ? `${st.agent_status} / ${st.agent_substage}` : st.agent_status
  lines.push(`${t('Agent stage')}: ${stage}`)
  const owner = ownerNow(task, st.owner_agent)
  // The stored role is the owner's: it goes with an owner who left.
  if (owner || (!st.owner_agent && st.role)) {
    const who = [owner, st.role].filter(Boolean).join(' · ')
    lines.push(`${t('Owner')}: ${who}`)
  }
  if (st.ball || st.waiting_on) {
    const ball = st.waiting_on ? `${st.ball || 'waiting'} (${st.waiting_on})` : st.ball
    lines.push(`${t('Ball')}: ${ball}`)
  }
  if (st.branch || st.worktree) {
    const where = [st.branch, st.worktree].filter(Boolean).join(' @ ')
    lines.push(`${t('Branch')}: ${where}`)
  }
  lines.push(...activeParticipants(task).map(participantLine))
  if (st.reason) lines.push(`${t('Reason')}: ${st.reason}`)
  if (st.next_step) lines.push(`${t('Next step')}: ${st.next_step}`)
  return lines.join('\n')
}

export function secondLayerMark(task: FourDTaskFields, layer: BoardLayer): SecondLayerMark | null {
  if (layer === 'my') {
    const st = task.agent_state
    if (!st) return null
    const team = activeParticipants(task)
    const tooltip = buildAgentTooltip(st, task)
    if (st.agent_status === 'todo' || st.agent_status === 'parked') {
      return { tone: 'silver', color: LAYER_DOT_COLORS.silver, mono: '', tooltip }
    }
    if (st.agent_status === 'doing') {
      const verifying = st.agent_substage === 'verifying' || st.agent_substage === 'integrating'
      const tone: LayerDotTone = verifying ? 'lavender' : 'indigo'
      const roleWord = st.role || (st.agent_substage === 'verifying' ? 'reviewing' : st.agent_substage === 'integrating' ? 'integrating' : 'working')
      const [one] = team
      // A team is named by its places; one agent by its place and what it does; without the list, by the stored owner.
      const mono = team.length > 1 ? teamCaption(task)
        : one ? [participantName(one), one.role || roleWord, one.critic_round ? `R${one.critic_round}` : ''].filter(Boolean).join(' · ')
          : [shortOwner(ownerNow(task, st.owner_agent)), roleWord].filter(Boolean).join(' · ')
      return { tone, color: LAYER_DOT_COLORS[tone], mono, tooltip }
    }
    if (st.agent_status === 'review') {
      const tone: LayerDotTone = isCleanAccept(task) ? 'teal' : 'lilac-rose'
      return { tone, color: LAYER_DOT_COLORS[tone], mono: '', tooltip }
    }
    return { tone: 'teal', color: LAYER_DOT_COLORS.teal, mono: '', tooltip }
  }

  // Symmetric dot on Agent board: where the card sits on My board.
  const st = normKey(task.status)
  if (st === 'doing') {
    return { tone: 'indigo', color: LAYER_DOT_COLORS.indigo, mono: '', tooltip: `${t('My board')}: Doing` }
  }
  if (st === 'review' || st === 'review-later') {
    return { tone: 'lilac-rose', color: LAYER_DOT_COLORS['lilac-rose'], mono: '', tooltip: `${t('My board')}: Review` }
  }
  if (st === 'done' || st === 'done-archived') {
    return { tone: 'teal', color: LAYER_DOT_COLORS.teal, mono: '', tooltip: `${t('My board')}: Done` }
  }
  const where = st === 'parked' ? 'Parked' : st === 'agent' ? 'From agents' : 'To do'
  return { tone: 'silver', color: LAYER_DOT_COLORS.silver, mono: '', tooltip: `${t('My board')}: ${where}` }
}

/* ---------------------------------------------------------------------------
 * Fractal columns & subcolumn projection (all collapsed by default)
 * ------------------------------------------------------------------------- */

export interface FractalColumn {
  key: string
  macroKey: string
  /** Canonical header label (strictly English macro names on both layers). */
  label: string
  /** Subcolumn short title when expanded (e.g. "P1", "Ready", "Working"). */
  subLabel?: string
  /** Macro column title shown on the leading subcolumn of an expanded group. */
  macroLabel?: string
  /** Next-transition arrow badge on Review subcolumns ("→ Doing", "→ Done"). */
  directionHint?: string
  className?: string
  strip?: boolean
  expandable?: boolean
  expanded?: boolean
  groupStart?: boolean
  groupEnd?: boolean
}

const MY_MACRO_COLUMNS: Array<{ key: string; label: string; className?: string; strip?: boolean; expandable?: boolean }> = [
  { key: 'unclassified', label: 'Unclassified' },
  { key: 'agent',        label: 'From agents',   strip: true },
  { key: 'todo',         label: 'To do',         className: 'state-todo',   expandable: true },
  { key: 'parked',       label: 'Parked',        strip: true },
  { key: 'doing',        label: 'Doing',         className: 'state-doing',  expandable: false },
  { key: 'review',       label: 'Review',        className: 'state-review', expandable: false },
  { key: 'review-later', label: 'Review later',  strip: true },
  { key: 'done',         label: 'Done',          className: 'state-done',   expandable: false },
  { key: 'done-archived', label: 'Done archived', strip: true },
]

const AGENT_MACRO_COLUMNS: Array<{ key: string; label: string; className?: string; strip?: boolean; expandable?: boolean }> = [
  { key: 'unclassified', label: 'Unclassified' },
  { key: 'todo',         label: 'To do',         className: 'state-todo',   expandable: true },
  { key: 'parked',       label: 'Parked',        strip: true },
  { key: 'doing',        label: 'Doing',         className: 'state-doing',  expandable: true },
  { key: 'review',       label: 'Review',        className: 'state-review', expandable: true },
  { key: 'done',         label: 'Done',          className: 'state-done',   expandable: false },
]

export function macroColumnsForLayer(layer: BoardLayer) {
  return layer === 'agent' ? AGENT_MACRO_COLUMNS : MY_MACRO_COLUMNS
}

function expandMacroColumn(
  col: { key: string; label: string; className?: string; strip?: boolean; expandable?: boolean },
  layer: BoardLayer,
  todoAxis: TodoAxis,
): FractalColumn[] {
  if (col.key === 'todo') {
    const defs = todoAxis === 'readiness'
      ? [
          { key: 'todo:readiness:ready', sub: 'Ready' },
          { key: 'todo:readiness:needs_answer', sub: 'Needs answer' },
          { key: 'todo:readiness:think', sub: 'Think' },
        ]
      : [
          { key: 'todo:queue:p1', sub: 'P1' },
          { key: 'todo:queue:p2', sub: 'P2' },
          { key: 'todo:queue:p3', sub: 'P3' },
        ]
    return defs.map((d, idx) => ({
      key: d.key,
      macroKey: 'todo',
      macroLabel: 'To do',
      label: `To do · ${d.sub}`,
      subLabel: d.sub,
      className: col.className,
      expandable: true,
      expanded: true,
      groupStart: idx === 0,
      groupEnd: idx === defs.length - 1,
    }))
  }
  if (col.key === 'doing' && layer === 'agent') {
    const defs = [
      { key: 'doing:sub:working', sub: 'Working' },
      { key: 'doing:sub:verifying', sub: 'Verifying' },
      { key: 'doing:sub:integrating', sub: 'Integrating' },
    ]
    return defs.map((d, idx) => ({
      key: d.key,
      macroKey: 'doing',
      macroLabel: 'Doing',
      label: `Doing · ${d.sub}`,
      subLabel: d.sub,
      className: col.className,
      expandable: true,
      expanded: true,
      groupStart: idx === 0,
      groupEnd: idx === defs.length - 1,
    }))
  }
  if (col.key === 'review' && layer === 'agent') {
    const defs = [
      { key: 'review:sub:to_launch', sub: 'To launch', hint: '→ Doing' },
      { key: 'review:sub:doing_blocked', sub: 'Doing (blocked)', hint: '→ Doing' },
      { key: 'review:sub:to_accept', sub: 'To accept', hint: '→ Done' },
    ]
    return defs.map((d, idx) => ({
      key: d.key,
      macroKey: 'review',
      macroLabel: 'Review',
      label: `Review · ${d.sub}`,
      subLabel: d.sub,
      directionHint: d.hint,
      className: col.className,
      expandable: true,
      expanded: true,
      groupStart: idx === 0,
      groupEnd: idx === defs.length - 1,
    }))
  }
  return [{ ...col, macroKey: col.key, expanded: false }]
}

export function buildFractalColumns({
  layer,
  hiddenCols,
  expandedCols,
  todoAxis,
}: {
  layer: BoardLayer
  hiddenCols: Record<string, boolean>
  expandedCols: Record<string, boolean>
  todoAxis: TodoAxis
}): FractalColumn[] {
  const macros = macroColumnsForLayer(layer).filter((c) => !hiddenCols[c.key])
  const out: FractalColumn[] = []
  for (const col of macros) {
    if (col.expandable && expandedCols[col.key]) {
      out.push(...expandMacroColumn(col, layer, todoAxis))
    } else {
      out.push({ ...col, macroKey: col.key, expanded: false })
    }
  }
  return out
}

function posNum(task: FourDTaskFields): number {
  const n = Number(task.position)
  return task.position !== undefined && task.position !== null && String(task.position).trim() !== '' && Number.isFinite(n)
    ? n
    : Number.POSITIVE_INFINITY
}

/**
 * For every stack (`stack_id`) inside one macro stage, find its head card
 * (smallest integer `position`). Tail members inherit their head's subcolumn
 * so `foldStacks` keeps the whole `⧉` stack together in one subcolumn.
 */
export function buildStackHeadMap<T extends FourDTaskFields>(
  tasks: T[],
  layer: BoardLayer,
): Map<string, T> {
  const heads = new Map<string, T>()
  for (const task of tasks) {
    if (task.archived_at || !task.stack_id) continue
    const macro = layer === 'agent' ? agentMacroStageOf(task) : myMacroStageOf(task)
    if (!macro) continue
    const composite = `${macro}\n${task.stack_id}`
    const prev = heads.get(composite)
    if (!prev || posNum(task) < posNum(prev)) {
      heads.set(composite, task)
    }
  }
  return heads
}

export function resolveFractalColumnKey(
  task: FourDTaskFields,
  {
    layer,
    visibleMacroKeys,
    expandedCols,
    todoAxis,
    stackHeads,
  }: {
    layer: BoardLayer
    visibleMacroKeys: Set<string>
    expandedCols: Record<string, boolean>
    todoAxis: TodoAxis
    stackHeads?: Map<string, FourDTaskFields>
  },
): string | null {
  const rawMacro = layer === 'agent' ? agentMacroStageOf(task) : myMacroStageOf(task)
  if (rawMacro === null) return null
  const macro = visibleMacroKeys.has(rawMacro) ? rawMacro : 'unclassified'
  const ref = (task.stack_id && stackHeads?.get(`${macro}\n${task.stack_id}`)) || task

  if (macro === 'todo' && expandedCols.todo) {
    return todoAxis === 'readiness'
      ? `todo:readiness:${todoReadinessOf(ref)}`
      : `todo:queue:${queuePriorityOf(ref)}`
  }
  if (macro === 'doing' && layer === 'agent' && expandedCols.doing) {
    return `doing:sub:${doingSubstageOf(ref)}`
  }
  if (macro === 'review' && layer === 'agent' && expandedCols.review) {
    return `review:sub:${reviewStageOf(ref)}`
  }
  return macro
}

/* ---------------------------------------------------------------------------
 * Drop target decoding (macro columns & fractal subcolumns)
 * ------------------------------------------------------------------------- */

export interface DecodedDropTarget {
  columnKey: string
  macroStatus: string
  priority?: QueuePriority
  readiness?: TodoReadiness
  /** `agent_substage` is '' for a drop on the whole Review column: `agentMoveForDrop` fills it per card. */
  agentMove?: { agent_status: AgentMacroStatus; agent_substage: AgentSubstage }
}

/**
 * The agent move a drop writes for one card, always with a canonical Review
 * stage — or null when the card already stands there: putting a card in
 * another place of its own column is an order change, not a move, and a
 * move written for it would start a new submission on the server.
 */
export function agentMoveForDrop(
  task: FourDTaskFields,
  decoded: DecodedDropTarget,
): { agent_status: AgentMacroStatus; agent_substage: AgentSubstage } | null {
  const target = decoded.agentMove
  if (!target) return null
  const move = target.agent_status === 'review'
    ? { agent_status: target.agent_status, agent_substage: normalizeReviewStage(target.agent_substage) ?? reviewStageForDrop(task) }
    : target
  if (agentMacroStageOf(task) !== move.agent_status) return move
  const stands: AgentSubstage = move.agent_status === 'review'
    ? reviewStageOf(task)
    : move.agent_status === 'doing' ? doingSubstageOf(task) : ''
  return stands === move.agent_substage ? null : move
}

export function parseDropTarget(targetKey: string, layer: BoardLayer = 'my'): DecodedDropTarget {
  if (targetKey.startsWith('todo:queue:')) {
    const q = targetKey.slice('todo:queue:'.length) as QueuePriority
    return {
      columnKey: targetKey,
      macroStatus: 'todo',
      priority: q === 'p1' || q === 'p3' ? q : 'p2',
      ...(layer === 'agent' ? { agentMove: { agent_status: 'todo', agent_substage: '' } } : {}),
    }
  }
  if (targetKey.startsWith('todo:readiness:')) {
    const r = targetKey.slice('todo:readiness:'.length) as TodoReadiness
    return {
      columnKey: targetKey,
      macroStatus: 'todo',
      readiness: r === 'think' || r === 'needs_answer' ? r : 'ready',
      ...(layer === 'agent' ? { agentMove: { agent_status: 'todo', agent_substage: '' } } : {}),
    }
  }
  if (targetKey.startsWith('doing:sub:')) {
    const sub = targetKey.slice('doing:sub:'.length) as DoingSubstage
    return {
      columnKey: targetKey,
      macroStatus: 'doing',
      agentMove: {
        agent_status: 'doing',
        agent_substage: sub === 'verifying' || sub === 'integrating' ? sub : 'working',
      },
    }
  }
  if (targetKey.startsWith('review:sub:')) {
    return {
      columnKey: targetKey,
      macroStatus: 'review',
      agentMove: {
        agent_status: 'review',
        agent_substage: normalizeReviewStage(targetKey.slice('review:sub:'.length)) ?? 'to_accept',
      },
    }
  }
  if (layer === 'agent' && ['todo', 'doing', 'review', 'done', 'parked'].includes(targetKey)) {
    const sub: AgentSubstage = targetKey === 'doing' ? 'working' : ''
    return {
      columnKey: targetKey,
      macroStatus: targetKey,
      agentMove: { agent_status: targetKey as AgentMacroStatus, agent_substage: sub },
    }
  }
  return { columnKey: targetKey, macroStatus: targetKey }
}

/** Sort key for a column or subcolumn: subcolumns share their parent macro column's sort mode. */
export function sortKeyForColumn(colKey: string): string {
  const colon = colKey.indexOf(':')
  return colon === -1 ? colKey : colKey.slice(0, colon)
}

/* ---------------------------------------------------------------------------
 * Partitioning helpers: From agents strip & collapsed looping Review
 * ------------------------------------------------------------------------- */

export function partitionFromAgents<T extends FourDTaskFields>(items: T[]): {
  critical: T[]
  mayNeed: T[]
} {
  const critical: T[] = []
  const mayNeed: T[] = []
  for (const item of items) {
    const att = effectiveAttentionOf(item)
    if (att === 'internal') continue
    if (att === 'critical') critical.push(item)
    else mayNeed.push(item)
  }
  return { critical, mayNeed }
}

export function partitionCollapsedReview<T extends FourDTaskFields>(
  items: T[],
  visibleLimit: number,
): {
  attention: T[]
  shownReady: T[]
  hiddenReadyCount: number
  totalReadyCount: number
} {
  const attention: T[] = []
  const ready: T[] = []
  for (const item of items) {
    if (isCleanAccept(item)) {
      ready.push(item)
    } else {
      attention.push(item)
    }
  }
  if (!Number.isFinite(visibleLimit)) {
    return { attention, shownReady: ready, hiddenReadyCount: 0, totalReadyCount: ready.length }
  }
  const budgetForReady = Math.max(0, visibleLimit - attention.length)
  const shownReady = ready.slice(0, budgetForReady)
  return {
    attention,
    shownReady,
    hiddenReadyCount: Math.max(0, ready.length - shownReady.length),
    totalReadyCount: ready.length,
  }
}

/* ---------------------------------------------------------------------------
 * Stored layer / origin / todo-axis preferences (remembered per board)
 * ------------------------------------------------------------------------- */

const LAYER_KEY = (board: string) => `sp-kanban-layer:${board}`
const ORIGIN_KEY = (board: string) => `sp-kanban-origin:${board}`
const TODO_AXIS_KEY = (board: string) => `sp-kanban-todo-axis:${board}`

export function readStoredLayer(board: string): BoardLayer {
  try {
    return localStorage.getItem(LAYER_KEY(board)) === 'agent' ? 'agent' : 'my'
  } catch {
    return 'my'
  }
}

export function storeLayer(board: string, layer: BoardLayer): void {
  try { persistPref(LAYER_KEY(board), layer) } catch { /* private mode */ }
}

export function readStoredOriginFilter(board: string): OriginFilter {
  try {
    const v = localStorage.getItem(ORIGIN_KEY(board))
    return v === 'human' || v === 'agent' ? v : 'all'
  } catch {
    return 'all'
  }
}

export function storeOriginFilter(board: string, filter: OriginFilter): void {
  try { persistPref(ORIGIN_KEY(board), filter) } catch { /* private mode */ }
}

export function readStoredTodoAxis(board: string): TodoAxis {
  try {
    return localStorage.getItem(TODO_AXIS_KEY(board)) === 'readiness' ? 'readiness' : 'queue'
  } catch {
    return 'queue'
  }
}

export function storeTodoAxis(board: string, axis: TodoAxis): void {
  try { persistPref(TODO_AXIS_KEY(board), axis) } catch { /* private mode */ }
}
