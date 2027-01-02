/**
 * Control Center 3 × 3 and the task window: the shapes the server answers
 * with (the frozen contract) and the pure reading of
 * them — what a cell holds, what a task's text shows, how a node is named
 * when a comment travels with it.
 */

import { createContext } from 'react'
import { useQuery } from '@tanstack/react-query'

import { getJson, newRequestId, postJson } from '../../lib/getJson'
import type { FragmentHighlightsView, FragmentQuoteItem } from '../chats/chatMarkup'
import type {
  AutoComplexityView, HandoverItemView, HumanAttention, QueuePriority, TaskAgentStateView, TaskAssessmentView, TaskOrigin, TaskTeamFields,
} from '../project/kanban/model'

export type { HandoverItemView, HumanAttention, QueuePriority }

export type ReviewStage = 'to_launch' | 'doing_blocked' | 'to_accept'
export type View = 'my' | 'coordinator'
export const STAGES: ReviewStage[] = ['to_launch', 'doing_blocked', 'to_accept']
export const ATTENTIONS: HumanAttention[] = ['critical', 'may_need', 'internal']

export interface ChoiceQuestionView {
  question_id: string
  prompt: string
  multi: boolean
  options: string[]
  recommended_idx: number | null
  selected_indices: number[]
}

export interface BeforeAfterImageView { id: string; url: string; caption: string; slot: 'before' | 'after' | 'proof' }
export interface BeforeAfterView { before: string; after: string; images: BeforeAfterImageView[] }
export interface EvidenceFactView { label: string; value: string; kind: 'commit' | 'test' | 'note' | 'file' | 'metric' }

export interface TaskItemCommentView {
  comment_id: string
  task_id: string
  entry_id: string
  batch_note_id: string
  target_key: string
  target_label: string
  comment: string
  actor: string
  at: string
}

export interface TaskEntryView {
  entry_id: string
  task_id: string
  seq: number
  at: string
  actor: string
  actor_role: string
  entry_class: 'progress' | 'decision'
  kind: 'progress' | 'handoff' | 'critic_round' | 'context' | 'question' | 'proposal' | 'blocker' | 'delivery' | 'verdict'
  stage: '' | ReviewStage
  ball: '' | 'operator' | 'coordinator'
  status: 'logged' | 'open' | 'resolved' | 'superseded'
  supersedes_entry_id: string
  superseded_by_entry_id: string
  batch_note_id: string
  headline: string
  body_md: string
  choices: ChoiceQuestionView[]
  before_after: BeforeAfterView | null
  evidence: EvidenceFactView[]
  detail_requested_at: string
}

export interface ControlCenterCardView {
  task_id: string
  project: string
  task_title: string
  task_text: string
  status: string
  priority_queue: QueuePriority
  effective_origin: TaskOrigin
  effective_human_attention: HumanAttention
  stage: ReviewStage
  ball: 'operator' | 'coordinator'
  packed_in_batch_note_id: string
  submission_id: string
  entry_ids: string[]
  face: 'question' | 'proposal' | 'delivery'
  headline: string
  summary_md: string
  choices: ChoiceQuestionView[]
  leftovers: HandoverItemView[]
  before_after: BeforeAfterView | null
  evidence: EvidenceFactView[]
  has_details: boolean
  detail_requested_at: string
  item_comments: TaskItemCommentView[]
  owner_agent: string
  role: string
  branch: string
  sha: string
  lane: string
  updated_at: string
}

export interface ControlCenterBatchSectionView {
  task_id: string
  task_title: string
  task_text: string
  slice_md: string
  resolved: boolean
  resolution_label: string
  card: ControlCenterCardView | null
}

export interface ControlCenterBatchView {
  batch_id: string
  note_id: string
  project: string
  stage: ReviewStage
  human_attention: HumanAttention
  title: string
  summary: string
  intro_md: string
  sections: ControlCenterBatchSectionView[]
  total_n: number
  resolved_n: number
  item_comments: TaskItemCommentView[]
  updated_at: string
}

export interface ControlCenterSnapshot {
  cards: ControlCenterCardView[]
  batches: ControlCenterBatchView[]
  counts: {
    my_desk: Record<ReviewStage, Record<HumanAttention, number>>
    coordinator: Record<ReviewStage, Record<HumanAttention, number>>
  }
}

export interface BatchSliceView { note_id: string; note_title: string; intro_md: string; slice_md: string; updated_at: string }

export interface ChatFragmentEntryView {
  entry_id: string
  kind: 'chat_fragment'
  created_at: string
  at?: string
  agent_id: string
  session_id: string
  fragment_id: string
  topic_id: string
  turns: number[]
  importance: number
  importance_effective: number
  operator_tags: string[]
  cores: string[]
  tokens_est: number
  log: string
  quotes?: FragmentQuoteItem[]
  highlights?: FragmentHighlightsView
}

export type TaskThreadEntryView = TaskEntryView | ChatFragmentEntryView

export type TaskThreadResponse = TaskTeamFields & {
  task_id: string
  project: string
  task_title: string
  task_text: string
  status: string
  priority_queue: QueuePriority
  lane: string
  effective_origin: TaskOrigin
  effective_human_attention: HumanAttention
  agent_state: TaskAgentStateView | null
  assessment: TaskAssessmentView | null
  auto_complexity: AutoComplexityView
  active_card: ControlCenterCardView | null
  entries: TaskThreadEntryView[]
  batch_slices: BatchSliceView[]
  item_comments: TaskItemCommentView[]
}

export type VerdictAction =
  | 'launch_to_doing' | 'answer_and_resume' | 'pause_to_todo' | 'archive_proposal' | 'accept_to_done' | 'send_back' | 'set_attention'

export type LeftoverResolution = 'none' | 'new_task' | 'think_task'

/** What goes with a verdict on one task: the answers picked, the leftovers' fates, the comments written on its nodes. */
export interface VerdictExtras {
  comment?: string
  priority?: QueuePriority
  think?: boolean
  human_attention?: HumanAttention
  choice_answers?: Array<{ question_id: string; selected_indices: number[] }>
  item_resolutions?: Array<{ item_id: string; resolution: 'answered' | LeftoverResolution; comment?: string }>
  item_comments?: Array<{ target_key: string; target_label: string; comment: string; entry_id?: string; batch_note_id?: string }>
}

/**
 * The answer a question starts with. An open question comes with no selection
 * and the agent's recommendation; an answered one with what was selected.
 */
export const startingPick = (q: ChoiceQuestionView): number[] =>
  (q.selected_indices.length ? q.selected_indices : q.recommended_idx != null ? [q.recommended_idx] : [])

const ATTENTION_RANK: Record<HumanAttention, number> = { internal: 0, may_need: 1, critical: 2 }

/** A summary asks for the most attention any of its cards asks for. */
export const highestAttention = (cards: Array<Pick<ControlCenterCardView, 'effective_human_attention'>>): HumanAttention =>
  cards.reduce<HumanAttention>((top, c) => (ATTENTION_RANK[c.effective_human_attention] > ATTENTION_RANK[top] ? c.effective_human_attention : top), 'internal')

/** One summary holds cards of one project in one phase: the server refuses a mix. */
export const packsWith = (card: Pick<ControlCenterCardView, 'project' | 'stage'>, first: Pick<ControlCenterCardView, 'project' | 'stage'> | undefined) =>
  !first || (first.project === card.project && first.stage === card.stage)

/** The column's main move. */
export const primaryAction = (stage: ReviewStage): VerdictAction =>
  (stage === 'to_launch' ? 'launch_to_doing' : stage === 'doing_blocked' ? 'answer_and_resume' : 'accept_to_done')

/** The names a comment's node is sent under (`target_key`). */
export const nodeKey = {
  question: (id: string) => `question:${id}`,
  batchTask: (noteId: string, taskId: string) => `batch_task:${noteId}:${taskId}`,
  leftover: (id: string) => `leftover:${id}`,
  beforeAfter: 'block:before_after',
  image: (id: string) => `image:${id}`,
  evidence: 'block:evidence',
  entry: (id: string) => `entry:${id}`,
  card: (taskId: string) => `card:${taskId}`,
  batch: (noteId: string) => `batch:${noteId}`,
}

/** A card's key on the desk: one submission of one task. */
export const cardKey = (card: Pick<ControlCenterCardView, 'task_id' | 'submission_id'>) => `${card.task_id}:${card.submission_id}`

export type CellItem =
  | { type: 'batch'; batch: ControlCenterBatchView; open: ControlCenterBatchSectionView[] }
  | { type: 'card'; card: ControlCenterCardView }

/** The sections of a summary that still wait for a decision (minus what was decided a moment ago, before the next read). */
export function openSections(batch: ControlCenterBatchView, gone: ReadonlySet<string> = new Set()): ControlCenterBatchSectionView[] {
  return batch.sections.filter((s) => !s.resolved && s.card && !gone.has(cardKey(s.card)))
}

/**
 * What one cell holds, by project. My desk: the summaries, and the cards for
 * the operator that no summary holds. Coordinator: every open card, one by one.
 */
export function cellItems(
  snapshot: ControlCenterSnapshot | undefined, view: View, stage: ReviewStage, attention: HumanAttention, gone: ReadonlySet<string> = new Set(),
): Array<{ project: string; items: CellItem[] }> {
  if (!snapshot) return []
  const by = new Map<string, CellItem[]>()
  const put = (project: string, item: CellItem) => { by.set(project, [...(by.get(project) ?? []), item]) }
  if (view === 'my') {
    for (const batch of snapshot.batches) {
      const open = openSections(batch, gone)
      if (open.length && batch.stage === stage && batch.human_attention === attention) put(batch.project, { type: 'batch', batch, open })
    }
  }
  for (const card of snapshot.cards) {
    if (card.stage !== stage || card.effective_human_attention !== attention || gone.has(cardKey(card))) continue
    if (view === 'my' && (card.ball !== 'operator' || card.packed_in_batch_note_id)) continue
    put(card.project, { type: 'card', card })
  }
  return [...by].map(([project, items]) => ({ project, items }))
}

/** The cards a cell's mass button decides. */
export function cellCards(groups: Array<{ items: CellItem[] }>): ControlCenterCardView[] {
  return groups.flatMap((g) => g.items).flatMap((item) => (item.type === 'card' ? [item.card] : item.open.map((s) => s.card!)))
}

/** A task's text is shown whole up to this length; a longer one is cut to TEXT_CUT with "Show all". */
export const TEXT_WHOLE = 480
export const TEXT_CUT = 240

/** The first part of a long text, ended at a word; null when the text is short enough to show whole. */
export function excerptOf(text: string): string | null {
  if (text.length <= TEXT_WHOLE) return null
  const cut = text.slice(0, TEXT_CUT)
  const at = cut.search(/\s\S*$/)
  return (at > TEXT_CUT / 2 ? cut.slice(0, at) : cut).trimEnd()
}

/** The first words of a node's text, as the label its comment travels with. */
export const brief = (text: string, max = 64) => (text.length > max ? text.slice(0, max - 1).trimEnd() + '…' : text)

export const shortAgent = (id: string) => (id.length > 14 ? id.slice(0, 12) : id)

/* ------------------------------------------------------------------ the server */


/** Under `tasks`, so the page's freshness poll reads it again when a task or a note moves. */
export const CONTROL_CENTER_KEY = ['tasks', 'control-center'] as const
export const threadKey = (taskId: string) => ['tasks', 'thread', taskId] as const

/** The snapshot of one project, or of all of them for ''. */
export function useControlCenter(project = '') {
  return useQuery({
    queryKey: [...CONTROL_CENTER_KEY, project],
    queryFn: ({ signal }) => getJson<ControlCenterSnapshot>(`/api/control-center${project ? `?project=${encodeURIComponent(project)}` : ''}`, signal),
    staleTime: 4_000,
  })
}

/** Read when Review or Task Thread is in view; the task's card alone does not ask for it. */
export function useTaskThread(taskId: string, enabled = true) {
  return useQuery({
    queryKey: threadKey(taskId),
    enabled,
    queryFn: ({ signal }) => getJson<TaskThreadResponse>(`/api/tasks/${encodeURIComponent(taskId)}/thread`, signal),
    retry: false,
  })
}

/** What a write answers with: the id an undo names. */
export interface OpAnswer { op_id?: string; ok?: boolean; code?: string; reason?: string }
export interface BatchAnswer { op_id?: string; committed_n?: number; rejected_n?: number; results?: Record<string, OpAnswer> }

type Target = Pick<ControlCenterCardView, 'task_id' | 'submission_id'>

export function postVerdict(card: Target, action: VerdictAction, extras: VerdictExtras = {}): Promise<OpAnswer> {
  return postJson<OpAnswer>(`/api/tasks/${encodeURIComponent(card.task_id)}/verdict`, {
    request_id: newRequestId(), expected_submission_id: card.submission_id, action, ...extras,
  })
}

export function postBatchVerdict(items: Array<Target & VerdictExtras>, action: VerdictAction): Promise<BatchAnswer> {
  return postJson<BatchAnswer>('/api/tasks/batch-verdict', {
    request_id: newRequestId(),
    action,
    items: items.map(({ task_id, submission_id, ...extras }) => ({ task_id, expected_submission_id: submission_id, ...extras })),
  })
}

export interface CommentInput { target_key: string; target_label: string; comment: string; entry_id?: string }

/** Comments on a task's nodes, sent without a decision; `request_details` asks the agent for the full account. */
export function postComments(taskId: string, body: { comments: CommentInput[]; request_details?: boolean; batch_note_id?: string }): Promise<OpAnswer> {
  return postJson<OpAnswer>(`/api/tasks/${encodeURIComponent(taskId)}/comments`, { request_id: newRequestId(), ...body })
}

/** Coordinator: pack open cards into one summary note for My desk. The server asks for each task's section text. */
export function postBatch(body: { project?: string; stage: ReviewStage; human_attention: HumanAttention; title: string; task_ids: string[]; sections: Array<{ task_id: string; slice_md: string }> }): Promise<OpAnswer & { note_id?: string }> {
  return postJson('/api/control-center/batches', { request_id: newRequestId(), ...body })
}

/** Take back one verdict (with `taskId`), a batch verdict or a packed summary. */
export function postUndo(opId: string, taskId?: string): Promise<unknown> {
  return postJson('/api/control-center/undo', { request_id: newRequestId(), op_id: opId, ...(taskId ? { task_id: taskId } : {}) })
}

/**
 * How a task window was asked for: `chip` by a tk_ chip in a note or a chat
 * (it opens on Review when the task waits for the operator), `board` by
 * anything else (it opens on the task's card).
 */
export const TaskWindowOrigin = createContext<'board' | 'chip'>('board')

/** A card's few lines in a new summary note: what it is about, then its summary or its questions. */
export function sliceOf(card: ControlCenterCardView): string {
  const asked = card.choices.map((q) => `- ${q.prompt}`).join('\n')
  return [card.headline || card.task_title, card.summary_md, asked].filter(Boolean).join('\n\n')
}
