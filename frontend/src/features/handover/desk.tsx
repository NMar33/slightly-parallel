/**
 * The desk every piece of the Control Center and of the task window draws
 * from: the operator's marks that are not sent yet (picked answers, the fate
 * of leftovers, comments on nodes), the moves that send them, and the small
 * parts — the phase dot, the id chips, a node's comment, the task's text.
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { MessageSquare } from 'lucide-react'

import { useFocusMode } from '../../components/FocusMode'
import { Button } from '../../components/primitives/Button'
import { toast } from '../../components/primitives/Toast'
import { t } from '../../i18n/scope/handover'
import { fail } from '../../lib/getJson'
import {
  cardKey, CONTROL_CENTER_KEY, excerptOf, startingPick, postBatchVerdict, postComments, postUndo, postVerdict, threadKey,
  type ChoiceQuestionView, type CommentInput, type ControlCenterCardView, type HumanAttention, type LeftoverResolution, type QueuePriority,
  type ReviewStage, type VerdictAction, type VerdictExtras, type View,
} from './contract'

export type TaskTab = 'review' | 'history' | 'card'
/** One view in the window over the desk: a task, or a note. */
export type Layer = { kind: 'task'; id: string; tab: TaskTab; siblings: string[]; /** Open on Review if the task turns out to wait for the operator. */ auto?: boolean } | { kind: 'note'; id: string }
/** How a tab is asked for: a tab, or `auto` — Review when the task waits for the operator, else its card. */
export type AskedTab = TaskTab | 'auto'

/** The tab a window starts on: `auto` is Review for a task known to wait; unknown, it starts on the card and looks. */
export const tabOf = (asked: AskedTab, waits: boolean): { tab: TaskTab; auto?: boolean } =>
  (asked !== 'auto' ? { tab: asked } : waits ? { tab: 'review' } : { tab: 'card', auto: true })

/**
 * A comment written on one node and not sent yet. A summary's own comment has
 * `taskId` ''. `submission_id`: the handing-in the node belongs to — the comment
 * stays with it and never travels with a later one of the same task.
 */
export interface Draft extends CommentInput { taskId: string; batch_note_id?: string; submission_id?: string }
/** The node a comment is written on. */
export type DraftNode = Pick<Draft, 'taskId' | 'target_key' | 'submission_id'>

export interface Desk {
  view: View
  detailed: boolean
  busy: boolean
  /** Cards decided a moment ago: hidden until the server's next answer. */
  gone: ReadonlySet<string>
  /** The answer shown for a question: the operator's pick, else what the agent preselected. */
  picked: (card: ControlCenterCardView, q: ChoiceQuestionView) => number[]
  pick: (card: ControlCenterCardView, q: ChoiceQuestionView, index: number) => void
  leftover: (card: ControlCenterCardView, itemId: string) => LeftoverResolution
  setLeftover: (card: ControlCenterCardView, itemId: string, to: LeftoverResolution) => void
  draft: (node: DraftNode) => string
  setDraft: (draft: Draft) => void
  /** The unsent comments of a task; with `submissionId`, without those written on another handing-in. */
  draftsOf: (taskId: string, submissionId?: string) => Draft[]
  /** `noteId`: the card is decided inside that summary; the summary's own comment goes with it. */
  decide: (card: ControlCenterCardView, action: VerdictAction, more?: { comment?: string; priority?: QueuePriority; think?: boolean; human_attention?: HumanAttention }, noteId?: string) => Promise<void>
  decideMany: (cards: ControlCenterCardView[], action: VerdictAction, noteId?: string) => Promise<void>
  /** Send the comments of a task's nodes with no decision; `requestDetails` asks the agent for the full account. */
  sendComments: (taskId: string, opts?: { requestDetails?: boolean; noteId?: string; submissionId?: string }) => Promise<void>
  /** Take back the newest decision, or the one named: a notification's button names its own. */
  undo: (opId?: string) => Promise<void>
  undoDepth: number
  remember: (label: string, opId: string | undefined, taskId?: string) => void
  openTask: (taskId: string, tab?: AskedTab) => void
  openNote: (noteId: string) => void
  /** Coordinator: the cards ticked for a new summary. */
  ticked: ReadonlySet<string>
  toggleTick: (taskId: string) => void
  /** A summary holds one project in one phase: a card of another cannot join the ticked ones. */
  canTick: (card: ControlCenterCardView) => boolean
}

const Ctx = createContext<Desk | null>(null)
export const DeskProvider = Ctx.Provider
export function useDesk(): Desk {
  const value = useContext(Ctx)
  if (!value) throw new Error('The desk context is missing')
  return value
}

const UNDO_DEPTH = 25
type Marks = { choices: Record<string, number[]>; leftovers: Record<string, LeftoverResolution>; drafts: Record<string, Draft> }
const NO_MARKS: Marks = { choices: {}, leftovers: {}, drafts: {} }
const draftKey = (node: DraftNode) => `${node.taskId}|${node.submission_id ?? ''}|${node.target_key}`
/** A mark belongs to one handing-in of a task: the next one, with the same question or leftover ids, starts clean. */
const markKey = (card: Pick<ControlCenterCardView, 'task_id' | 'submission_id'>, id: string) => `${cardKey(card)}|${id}`

/** The part of the desk that does not depend on where it is drawn: marks, moves, undo. The host adds the view and the openers. */
export function useDeskState(): Omit<Desk, 'view' | 'detailed' | 'openTask' | 'openNote' | 'ticked' | 'toggleTick' | 'canTick'> {
  const qc = useQueryClient()
  const [marks, setMarks] = useState<Marks>(NO_MARKS)
  const [busy, setBusyState] = useState(false)
  // One request at a time, also for a caller that holds an older render: a shortcut, a notification's button.
  const working = useRef(false)
  const setBusy = useCallback((on: boolean) => { working.current = on; setBusyState(on) }, [])
  const [gone, setGone] = useState<ReadonlySet<string>>(new Set())
  const [undos, setUndos] = useState<Array<{ label: string; opId: string; taskId?: string }>>([])
  const live = useRef({ marks, undos })
  live.current = { marks, undos }

  const again = useCallback((taskIds: string[]) => {
    void qc.invalidateQueries({ queryKey: CONTROL_CENTER_KEY })
    void qc.invalidateQueries({ queryKey: ['tasks'] })
    void qc.invalidateQueries({ queryKey: ['lens'] })
    for (const id of taskIds) void qc.invalidateQueries({ queryKey: threadKey(id) })
  }, [qc])

  const undo = useCallback(async (opId?: string) => {
    if (working.current) return
    const list = live.current.undos
    // A decision already taken back, or one that left the list, is not there to take back again.
    const last = opId ? list.find((u) => u.opId === opId) : list.at(-1)
    if (!last) return
    setBusy(true)
    try {
      await postUndo(last.opId, last.taskId)
      setUndos((u) => u.filter((x) => x.opId !== last.opId))
      setGone(new Set())
      toast(t('Undone: {what}', { what: last.label }))
    } catch (e) { fail(e) } finally { setBusy(false); again(last.taskId ? [last.taskId] : []) }
  }, [again, setBusy])

  const remember = useCallback<Desk['remember']>((label, opId, taskId) => {
    if (opId) setUndos((u) => [...u, { label, opId, taskId }].slice(-UNDO_DEPTH))
    const action = { label: UNDO_WORD, onClick: () => void undo(opId) }
    toast(label, opId ? { action } : undefined)
  }, [undo])

  const draftsOf = useCallback<Desk['draftsOf']>((taskId, submissionId) => Object.values(live.current.marks.drafts)
    .filter((d) => d.taskId === taskId && d.comment.trim() && (!submissionId || !d.submission_id || d.submission_id === submissionId)), [])
  /** Drop what was sent: the marks of these handings-in (of every one, for a card given with no submission). */
  const forget = useCallback((cards: Array<Pick<ControlCenterCardView, 'task_id' | 'choices' | 'leftovers'> & { submission_id?: string }>, noteId?: string) => setMarks((m) => {
    const sent = new Map(cards.map((c) => [c.task_id, c.submission_id]))
    const drafts = Object.fromEntries(Object.entries(m.drafts).filter(([, d]) => {
      if (noteId && d.taskId === '' && d.batch_note_id === noteId) return false
      if (!sent.has(d.taskId)) return true
      const submission = sent.get(d.taskId)
      return Boolean(submission && d.submission_id && d.submission_id !== submission)
    }))
    const choices = { ...m.choices }
    const leftovers = { ...m.leftovers }
    for (const c of cards) {
      if (!c.submission_id) continue
      const of = { task_id: c.task_id, submission_id: c.submission_id }
      for (const q of c.choices) delete choices[markKey(of, q.question_id)]
      for (const item of c.leftovers) delete leftovers[markKey(of, item.item_id)]
    }
    return { choices, leftovers, drafts }
  }), [])

  /** What travels with a verdict on one card: its answers, its leftovers' fates, the comments of its nodes. */
  const extrasOf = useCallback((card: ControlCenterCardView, shared: Draft[] = [], noteId?: string): VerdictExtras => {
    const m = live.current.marks
    // A comment written in a summary keeps the note it belongs to, so the summary shows it too.
    const comments = [...draftsOf(card.task_id, card.submission_id), ...shared].map(({ target_key, target_label, comment, entry_id, batch_note_id }) => ({
      target_key, target_label, comment, ...(entry_id ? { entry_id } : {}), ...(batch_note_id ?? noteId ? { batch_note_id: batch_note_id ?? noteId } : {}),
    }))
    return {
      ...(card.choices.length ? { choice_answers: card.choices.map((q) => ({ question_id: q.question_id, selected_indices: answerOf(m, card, q) })) } : {}),
      ...(card.leftovers.length ? { item_resolutions: card.leftovers.map((item) => ({ item_id: item.item_id, resolution: m.leftovers[markKey(card, item.item_id)] ?? 'none' })) } : {}),
      ...(comments.length ? { item_comments: comments } : {}),
    }
  }, [draftsOf])

  const sharedOf = (noteId?: string) => (noteId ? Object.values(live.current.marks.drafts).filter((d) => d.taskId === '' && d.batch_note_id === noteId && d.comment.trim()) : [])

  const decide = useCallback<Desk['decide']>(async (card, action, more = {}, noteId) => {
    setBusy(true)
    try {
      const sent = await postVerdict(card, action, { ...(action === 'set_attention' ? {} : extrasOf(card, sharedOf(noteId), noteId)), ...more })
      if (action !== 'set_attention') { forget([card], noteId); setGone((g) => new Set(g).add(cardKey(card))) }
      remember(`${card.task_id}: ${ACTION_WORD[action]}`, sent.op_id, card.task_id)
    } catch (e) { fail(e) } finally { setBusy(false); again([card.task_id]) }
  }, [again, extrasOf, forget, remember, setBusy])

  const decideMany = useCallback<Desk['decideMany']>(async (cards, action, noteId) => {
    if (!cards.length) return
    setBusy(true)
    try {
      const shared = sharedOf(noteId)
      const sent = await postBatchVerdict(cards.map((card) => ({ task_id: card.task_id, submission_id: card.submission_id, ...extrasOf(card, shared, noteId) })), action)
      const done = cards.filter((card) => { const r = sent.results?.[card.task_id]; return !r || r.ok !== false })
      const refused = cards.length - done.length
      forget(done, noteId)
      setGone((g) => new Set([...g, ...done.map(cardKey)]))
      remember(`${ACTION_WORD[action]}: ${done.length}`, done.length ? sent.op_id : undefined)
      if (refused) toast.error(t('{n} could not be decided: they changed in the meantime.', { n: refused }))
    } catch (e) { fail(e) } finally { setBusy(false); again(cards.map((c) => c.task_id)) }
  }, [again, extrasOf, forget, remember, setBusy])

  const sendComments = useCallback<Desk['sendComments']>(async (taskId, opts = {}) => {
    const comments = [...draftsOf(taskId, opts.submissionId), ...sharedOf(opts.noteId)].map(({ target_key, target_label, comment, entry_id }) => ({ target_key, target_label, comment, ...(entry_id ? { entry_id } : {}) }))
    if (!comments.length && !opts.requestDetails) return
    setBusy(true)
    try {
      await postComments(taskId, { comments, ...(opts.requestDetails ? { request_details: true } : {}), ...(opts.noteId ? { batch_note_id: opts.noteId } : {}) })
      forget([{ task_id: taskId, submission_id: opts.submissionId, choices: [], leftovers: [] }])
      toast(opts.requestDetails ? t('{id}: the agent is asked for the details', { id: taskId }) : t('{id}: the comments are sent, nothing else changed', { id: taskId }))
    } catch (e) { fail(e) } finally { setBusy(false); again([taskId]) }
  }, [again, draftsOf, forget, setBusy])

  return useMemo(() => ({
    busy, gone, decide, decideMany, sendComments, undo, undoDepth: undos.length, remember, draftsOf,
    picked: (card, q) => answerOf(marks, card, q),
    pick: (card, q, index) => setMarks((m) => {
      const key = markKey(card, q.question_id)
      const now = answerOf(m, card, q)
      const next = !q.multi ? [index] : now.includes(index) ? now.filter((x) => x !== index) : [...now, index].sort((a, b) => a - b)
      return { ...m, choices: { ...m.choices, [key]: next } }
    }),
    leftover: (card, itemId) => marks.leftovers[markKey(card, itemId)] ?? 'none',
    setLeftover: (card, itemId, to) => setMarks((m) => ({ ...m, leftovers: { ...m.leftovers, [markKey(card, itemId)]: to } })),
    draft: (node) => marks.drafts[draftKey(node)]?.comment ?? '',
    setDraft: (d) => setMarks((m) => {
      const drafts = { ...m.drafts }
      if (d.comment) drafts[draftKey(d)] = d
      else delete drafts[draftKey(d)]
      return { ...m, drafts }
    }),
  }), [busy, gone, decide, decideMany, sendComments, undo, undos.length, remember, draftsOf, marks])
}

/** The answer to a question of this handing-in: the operator's pick among the options it has now, else where it starts. */
function answerOf(m: Marks, card: Pick<ControlCenterCardView, 'task_id' | 'submission_id'>, q: ChoiceQuestionView): number[] {
  const own = m.choices[markKey(card, q.question_id)]
  return own ? own.filter((i) => i < q.options.length) : startingPick(q)
}

export const UNDO_WORD = 'Undo'
export const STAGE_WORD: Record<ReviewStage, string> = { to_launch: 'To launch', doing_blocked: 'Doing', to_accept: 'To accept' }
export const ATTENTION_WORD: Record<HumanAttention, string> = { critical: 'Critical', may_need: 'May need', internal: 'Internal' }
export const PRIMARY_WORD: Record<ReviewStage, string> = { to_launch: 'Launch → Doing', doing_blocked: 'Answer & Resume', to_accept: 'Accept → Done' }
const ACTION_WORD: Record<VerdictAction, string> = {
  launch_to_doing: 'Launch → Doing', answer_and_resume: 'Answer & Resume', pause_to_todo: 'To do', archive_proposal: 'Archive',
  accept_to_done: 'Accept → Done', send_back: 'Send back → Doing', set_attention: 'Attention',
}
export const STAGE_HINT: Record<ReviewStage, () => string> = {
  to_launch: () => t('Before the start: your answer sends the task to Doing'),
  doing_blocked: () => t('An agent stopped mid-work and waits for your answer'),
  to_accept: () => t('Finished work: accept to Done or send back'),
}

/** The 8px phase dot of the board's second layer: silver, indigo, lavender, lilac, brand. */
export function Dot({ tone }: { tone: ReviewStage | HumanAttention }) {
  return <span aria-hidden className={`cc3-dot cc3-dot-${tone}`} />
}

const CHIP = 'inline-flex items-baseline gap-4 rounded-input border border-border-subtle bg-elevated px-4 text-11 font-mono leading-[18px] whitespace-nowrap text-tertiary cursor-pointer hover:text-primary hover:border-border-strong'

/** A tk_ chip: opens the task in the window over the page. */
export function TkChip({ id, tab = 'review' }: { id: string; tab?: TaskTab }) {
  const { openTask } = useDesk()
  return <button type="button" data-chip={id} title={t('Open the task: {id}', { id })} onClick={() => openTask(id, tab)} className={CHIP}>{id}</button>
}

/** An nt_ chip: opens the note in the window over the page. */
export function NtChip({ id, children }: { id: string; children?: ReactNode }) {
  const { openNote } = useDesk()
  return (
    <button type="button" data-chip={id} title={t('Open the note: {id}', { id })} onClick={() => openNote(id)} className={CHIP}>
      {id}{children && <span className="text-secondary font-sans">{children}</span>}
    </button>
  )
}

/**
 * The comment of one node: a quiet button beside the node and, once opened or
 * written, a field right under it. The words stay with the node until a
 * decision or "Send comments" delivers them, each with the node it is about.
 */
export function useNodeComment(node: Omit<Draft, 'comment'>): { button: ReactNode; panel: ReactNode } {
  const { draft, setDraft } = useDesk()
  const text = draft(node)
  const [open, setOpen] = useState(false)
  const input = useRef<HTMLTextAreaElement>(null)
  const shown = open || text !== ''
  useEffect(() => { if (open) input.current?.focus() }, [open])
  const title = t('Comment on: {label}', { label: node.target_label })
  const focus = useFocusMode(input, title)
  const button = (
    <Button variant="ghost" size="sm" className={`shrink-0 !px-4 ${text ? '!text-brand' : ''}`} aria-label={title} title={title}
      aria-expanded={shown} iconLeft={<MessageSquare size={14} />}
      onClick={() => { if (shown && !text) setOpen(false); else { setOpen(true); input.current?.focus() } }} />
  )
  const panel = shown && (
    <div className="flex items-start gap-6 min-w-0" data-comment={node.target_key}>
      {focus.frame(
        <textarea ref={input} rows={1} value={text} maxLength={2000} aria-label={title} placeholder={t('Write a comment…')}
          className="cc3-comment resize-y w-full min-w-0 rounded-input border border-border-default bg-base px-8 py-4 text-12 text-primary"
          onChange={(event) => setDraft({ ...node, comment: event.target.value })}
          onKeyDown={(event) => {
            // In focus mode Escape only puts the field back.
            if (focus.keyDown(event) || event.key !== 'Escape') return
            event.stopPropagation()
            if (!text) setOpen(false)
            event.currentTarget.blur()
          }} />,
      )}
      <span className="mt-2">{focus.button}</span>
      {text && <Button variant="danger-text" size="bare" className="mt-4 shrink-0" onClick={() => { setDraft({ ...node, comment: '' }); setOpen(false) }}>{t('clear')}</Button>}
    </div>
  )
  return { button, panel }
}

/**
 * The task's own text, always in view: whole when short; a long one starts as
 * its first lines with "Show all" in the line, and folds back with "Show less".
 */
export function TaskText({ text, quiet = false }: { text: string; quiet?: boolean }) {
  const [all, setAll] = useState(false)
  const short = excerptOf(text)
  if (!text.trim()) return null
  const more = 'font-mono text-11 text-tertiary hover:text-primary whitespace-nowrap'
  return (
    <p data-task-text={short == null ? 'whole' : all ? 'open' : 'cut'}
      className={`m-0 whitespace-pre-wrap break-words max-w-[78ch] border-l border-border-strong pl-12 ${quiet ? 'text-12 text-tertiary' : 'text-13 leading-[1.6] text-secondary'}`}>
      {short == null || all ? text : short}
      {short != null && !all && <>… <button type="button" className={more} onClick={() => setAll(true)}>{t('Show all')}</button></>}
      {short != null && all && <> <button type="button" className={more} onClick={() => setAll(false)}>{t('Show less')}</button></>}
    </p>
  )
}
