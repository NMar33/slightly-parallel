/**
 * The one task window of Slightly Parallel: three tabs — Review (what waits
 * for the operator, or the last delivery), Task Thread (every record of the
 * task, with only its own cut of a summary note) and Task card (the task
 * editor itself). The tabs stand in the window's top bar, beside the ×, and
 * do not move with the length of the task's text or of a tab (the window
 * hangs from the top of the page and grows downward); one line under the bar
 * says which task this is on every tab, and the task's title and text are
 * read on Review and Task Thread — on Task card they are the editor's own
 * fields. It opens over the page as a stack of views: a note opened
 * from a task, a task opened from that note; Escape and "Back" step one view
 * back to where the reading stopped, the scrim and × close the window.
 *
 * `Overlay` is that window for a host that keeps the stack (the Control
 * Center). The default export is the window for every other page: it stands
 * where the task editor's own window stood (project/kanban/TaskWindow).
 */

import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ComponentProps } from 'react'
import { createPortal } from 'react-dom'
import { useQuery } from '@tanstack/react-query'
import { ArrowLeft, ChevronLeft, ChevronRight, X } from 'lucide-react'

import { ImageZoom } from '../../components/ImageZoom'
import { Modal } from '../../components/Modal'
import { Badge, type BadgeTone } from '../../components/primitives/Badge'
import { Button } from '../../components/primitives/Button'
import { Segmented } from '../../components/Segmented'
import { LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/handover'
import { fetchTaskRow } from '../calendar/tasks'
import { NoteText } from '../notes/render/blocks'
import { ProjectMark } from '../notes/render/parts'
import { SurfaceTaskOpener } from '../notes/render/taskOpener'
import { Confirm } from '../../components/Confirm'
import { statusLabel } from '../project/kanban/editor/StatusRow'
import { TaskTeam } from '../project/kanban/editor/Team'
import { hasPendingHandover, ownerNow } from '../project/kanban/model'
import { TaskAddModal, TaskEditorEmbedded } from '../project/kanban/TaskEditor'
import { AttentionSelect } from './cards'
import { ChatFragmentEntry } from './ChatFragmentEntry'
import {
  brief, nodeKey, shortAgent, useTaskThread,
  type BeforeAfterImageView, type ControlCenterBatchView, type ControlCenterCardView, type TaskEntryView, type TaskItemCommentView, type TaskThreadResponse,
} from './contract'
import { DeskProvider, NtChip, tabOf, TaskText, useDesk, useDeskState, useNodeComment, type Desk, type Layer, type TaskTab } from './desk'
import { LeftoverRow, openLeftovers, QuestionBlock } from './ExpandedRow'
import { NoteWindow } from './NoteWindow'
import { Decide } from './ReadyToClose'
import './handover.css'

type EditorProps = ComponentProps<typeof TaskAddModal>

/** The task editor without its own modal frame: this window is the frame. */
function EmbeddedEditor(props: EditorProps) {
  return (
    <div className="cc3-editor" data-editor={props.existingTask?.id}>
      <TaskEditorEmbedded.Provider value>
        <TaskAddModal key={props.existingTask?.id} {...props} />
      </TaskEditorEmbedded.Provider>
    </div>
  )
}

/** Task card: the editor on the task as the server holds it now. */
function CardTab({ taskId, given, onClose, onKept }: { taskId: string; given?: EditorProps; onClose: () => void; /** The editor saved what it held. */ onKept: () => void }) {
  const desk = useDesk()
  const got = useQuery({ queryKey: ['tasks', 'window-card', taskId], queryFn: ({ signal }) => fetchTaskRow(taskId, signal), retry: false, staleTime: 0, enabled: !given })
  // Another task opens over this one, so an edit that is not saved yet is there on the way back.
  const openOther = (id: string) => desk.openTask(id, 'card')
  if (given) return <EmbeddedEditor {...given} onOpenOther={openOther} onSaved={(o) => { onKept(); given.onSaved(o) }} />
  if (got.isPending) return <p className="m-0 text-13 text-tertiary" role="status">{t('Loading the card…')}</p>
  if (!got.data) return <p className="m-0 text-13 text-secondary" role="alert">{t('The task could not be read.')}</p>
  return (
    <EmbeddedEditor projectCode={got.data.project ?? ''} initialStatus={got.data.status || 'unclassified'} existingTask={got.data}
      onOpenOther={openOther} onClose={onClose} onSaved={(o) => { onKept(); if (!o?.keepOpen) void got.refetch() }} />
  )
}

function Shot({ card, image, images, index }: { card: ControlCenterCardView; image: BeforeAfterImageView; images: BeforeAfterImageView[]; index: number }) {
  const [large, setLarge] = useState<number | null>(null)
  const label = image.caption || image.slot
  const comment = useNodeComment({ taskId: card.task_id, submission_id: card.submission_id, target_key: nodeKey.image(image.id), target_label: label })
  const slot = image.slot === 'before' ? t('Before') : image.slot === 'after' ? t('After') : t('Evidence')
  return (
    <figure className="m-0 flex flex-col gap-4 min-w-0" data-shot={image.id}>
      <button type="button" onClick={() => setLarge(index)} aria-label={t('Open {image} large', { image: label })} className="block p-0 border-0 bg-transparent cursor-zoom-in text-left">
        <img src={image.url} alt={label} loading="lazy" className="block w-full rounded-input border border-border-default bg-base object-contain max-h-[360px]" />
      </button>
      <figcaption className="flex items-start gap-6 min-w-0">
        <span className={`${LABEL} shrink-0 mt-[2px]`}>{slot}</span>
        <span className="flex-1 min-w-0 text-12 text-tertiary">{image.caption}</span>
        {comment.button}
      </figcaption>
      {comment.panel}
      {large != null && createPortal(
        <ImageZoom images={images.map((x) => ({ url: x.url, label: x.caption || x.slot }))} index={large} onIndex={setLarge} onClose={() => setLarge(null)} />, document.body)}
    </figure>
  )
}

function SentComments({ rows }: { rows: TaskItemCommentView[] }) {
  if (!rows.length) return null
  return (
    <ul className="m-0 p-0 list-none flex flex-col gap-2" data-sent-comments>
      {rows.map((row) => (
        <li key={row.comment_id} className="text-13 text-primary break-words"><span className="text-11 text-tertiary">{brief(row.target_label, 48)}: </span>{row.comment}</li>
      ))}
    </ul>
  )
}

/** Review: the card that waits for a decision, read at ease; without one, the last delivery as it was handed over. */
function Review({ card, thread }: { card: ControlCenterCardView | null; thread: TaskThreadResponse | undefined }) {
  if (card) return <OpenReview card={card} />
  const last = [...(thread?.entries ?? [])].reverse().find((e): e is TaskEntryView => e.kind === 'delivery')
  if (!last) return <p className="m-0 text-13 text-tertiary">{t('Nothing of this task waits for your decision now.')}</p>
  return (
    <div className="flex flex-col gap-10 min-w-0" data-last-delivery={last.entry_id}>
      <span className={LABEL}>{t('The last delivery, decided')}</span>
      {last.headline && <p className="m-0 text-16 font-semibold text-primary break-words">{last.headline}</p>}
      {last.body_md && <div className="cc3-md"><NoteText text={last.body_md} /></div>}
    </div>
  )
}

function OpenReview({ card }: { card: ControlCenterCardView }) {
  const change = useNodeComment({ taskId: card.task_id, submission_id: card.submission_id, target_key: nodeKey.beforeAfter, target_label: t('Before → after') })
  const proof = useNodeComment({ taskId: card.task_id, submission_id: card.submission_id, target_key: nodeKey.evidence, target_label: t('Evidence') })
  const ba = card.before_after
  const leftovers = openLeftovers(card)
  return (
    <div className="flex flex-col gap-16 min-w-0" data-review={card.task_id}>
      {card.headline && <p className="m-0 text-16 font-semibold text-primary break-words">{card.headline}</p>}
      {card.summary_md && <div className="cc3-md max-w-[78ch]"><NoteText text={card.summary_md} /></div>}
      {ba && (ba.before || ba.after) && (
        <section className="flex flex-col gap-6 min-w-0" data-before-after>
          <div className="flex items-center gap-6"><span className={`${LABEL} flex-1`}>{t('Before → after')}</span>{change.button}</div>
          {ba.before && <p className="m-0 text-14 leading-[1.65] text-secondary break-words max-w-[78ch]"><span className={`${LABEL} mr-6`}>{t('Before')}</span>{ba.before}</p>}
          {ba.after && <p className="m-0 text-14 leading-[1.65] text-primary break-words max-w-[78ch]"><span className={`${LABEL} mr-6`}>{t('After')}</span>{ba.after}</p>}
          {change.panel}
        </section>
      )}
      {(ba?.images.length ?? 0) > 0 && (
        <div className="grid grid-cols-2 gap-12">
          {ba!.images.map((image, index) => <Shot key={image.id} card={card} image={image} images={ba!.images} index={index} />)}
        </div>
      )}
      {card.evidence.length > 0 && (
        <section className="flex flex-col gap-4 min-w-0" data-evidence>
          <div className="flex items-center gap-6"><span className={`${LABEL} flex-1`}>{t('Evidence')}</span>{proof.button}</div>
          <ul className="m-0 p-0 list-none flex flex-col gap-2">
            {card.evidence.map((fact, i) => (
              <li key={i} className="text-12 font-mono text-secondary break-words"><span className="text-tertiary">{fact.label}</span> {fact.value}</li>
            ))}
          </ul>
          {proof.panel}
        </section>
      )}
      {card.choices.map((q, i) => <QuestionBlock key={q.question_id} card={card} q={q} index={i} many={card.choices.length > 1} />)}
      {leftovers.length > 0 && (
        <section className="flex flex-col gap-6 min-w-0">
          <span className={LABEL}>{t('Leftovers')}</span>
          <ul className="m-0 p-0 list-none flex flex-col gap-6">{leftovers.map((item) => <LeftoverRow key={item.item_id} card={card} item={item} />)}</ul>
        </section>
      )}
      {card.item_comments.length > 0 && (
        <section className="flex flex-col gap-4 min-w-0"><span className={LABEL}>{t('Comments already sent')}</span><SentComments rows={card.item_comments} /></section>
      )}
    </div>
  )
}

const PLAQUE: Record<string, [BadgeTone, () => string]> = {
  question: ['info', () => t('Question')],
  proposal: ['info', () => t('Proposal')],
  waiting: ['warning', () => t('Waits for an answer')],
  delivery: ['active', () => t('Delivery')],
  verdict: ['done', () => t('Decision')],
  critic_round: ['neutral', () => t('Critic')],
  handoff: ['neutral', () => t('Handed over')],
}

function plaqueOf(entry: TaskEntryView): string | null {
  if (entry.entry_class === 'progress') return entry.kind === 'critic_round' || entry.kind === 'handoff' ? entry.kind : null
  if (entry.kind === 'delivery' || entry.kind === 'verdict') return entry.kind
  if (entry.status === 'open') return 'waiting'
  return entry.kind === 'proposal' ? 'proposal' : 'question'
}

function HistoryItem({ entry, comments }: { entry: TaskEntryView; comments: TaskItemCommentView[] }) {
  const comment = useNodeComment({ taskId: entry.task_id, target_key: nodeKey.entry(entry.entry_id), target_label: t('Record of {when}', { when: entry.at.slice(0, 16).replace('T', ' ') }), entry_id: entry.entry_id })
  const plaque = plaqueOf(entry)
  return (
    <li className="flex flex-col gap-4 min-w-0 border-l border-border-strong pl-12" data-entry={entry.entry_id}>
      <div className="flex items-center gap-6 flex-wrap min-w-0">
        {plaque && <Badge tone={PLAQUE[plaque]![0]}>{PLAQUE[plaque]![1]()}</Badge>}
        {entry.supersedes_entry_id && <Badge tone="active">{t('A later version')}</Badge>}
        {entry.status === 'superseded' && <Badge tone="neutral">{t('Replaced by a later version')}</Badge>}
        <span className="text-11 font-mono text-tertiary min-w-0 break-words">{[shortAgent(entry.actor), entry.actor_role, entry.at.slice(0, 16).replace('T', ' ')].filter(Boolean).join(' · ')}</span>
        {entry.batch_note_id && <NtChip id={entry.batch_note_id} />}
        <span className="ml-auto" />
        {comment.button}
      </div>
      {entry.headline && <p className="m-0 text-14 font-medium text-primary break-words max-w-[78ch]">{entry.headline}</p>}
      {entry.choices.map((q) => (
        <p key={q.question_id} className="m-0 text-13 text-primary break-words max-w-[78ch]">
          {q.prompt}{q.selected_indices.length > 0 && <span className="text-secondary"> — {q.selected_indices.map((i) => q.options[i]).filter(Boolean).join('; ')}</span>}
        </p>
      ))}
      {entry.body_md && <div className="cc3-md max-w-[78ch]"><NoteText text={entry.body_md} density="compact" /></div>}
      <SentComments rows={comments} />
      {comment.panel}
    </li>
  )
}

function History({ thread }: { thread: TaskThreadResponse }) {
  const desk = useDesk()
  // With no decision: the comments on the records, and those on the handing-in that waits now.
  const submissionId = thread.active_card?.submission_id
  const waiting = desk.draftsOf(thread.task_id, submissionId).length
  return (
    <div className="flex flex-col gap-16 min-w-0">
      {thread.batch_slices.map((slice) => (
        <section key={slice.note_id} className="rounded-input border border-border-subtle bg-base p-12 flex flex-col gap-6 min-w-0" data-cut={slice.note_id}>
          <span className={`${LABEL} inline-flex items-center gap-6`}>{t('From the summary')} <NtChip id={slice.note_id} /></span>
          <div className="cc3-md"><NoteText text={slice.slice_md} density="compact" /></div>
          {slice.intro_md && (
            <details className="text-13 text-secondary">
              <summary className="cursor-pointer text-11 font-mono text-tertiary hover:text-primary">{t('The summary\'s opening')}</summary>
              <p className="m-0 mt-4 font-medium text-primary">{slice.note_title}</p>
              <div className="cc3-md mt-2"><NoteText text={slice.intro_md} density="compact" /></div>
            </details>
          )}
        </section>
      ))}
      {thread.entries.length === 0 && <p className="m-0 text-13 text-tertiary">{t('No record of this task yet.')}</p>}
      <ol className="m-0 p-0 list-none flex flex-col gap-12">
        {thread.entries.map((entry) => {
          const itemComments = thread.item_comments.filter((c) => c.entry_id === entry.entry_id)
          if (entry.kind === 'chat_fragment') {
            return <ChatFragmentEntry key={entry.entry_id} taskId={thread.task_id} project={thread.project} entry={entry} comments={itemComments} />
          }
          return <HistoryItem key={entry.entry_id} entry={entry} comments={itemComments} />
        })}
      </ol>
      {waiting > 0 && !thread.active_card && (
        <div><Button variant="secondary" size="sm" disabled={desk.busy} onClick={() => void desk.sendComments(thread.task_id, { submissionId })}>{t('Send comments ({n})', { n: waiting })}</Button></div>
      )}
    </div>
  )
}

/** The foot of the window: the card's own comment and the moves, in reach under a long text. */
function Foot({ card }: { card: ControlCenterCardView }) {
  const comment = useNodeComment({ taskId: card.task_id, submission_id: card.submission_id, target_key: nodeKey.card(card.task_id), target_label: t('The whole card') })
  return (
    <footer className="cc3-foot" data-foot={card.task_id}>
      {comment.panel}
      <div className="flex items-center gap-6 min-w-0">
        <div className="flex-1 min-w-0"><Decide card={card} small here /></div>
        {comment.button}
      </div>
    </footer>
  )
}

function TaskView({ layer, shown, seed, given, tabSlot, onLayer, onClose }: {
  layer: Extract<Layer, { kind: 'task' }>
  /** False under a note opened from it: nothing is drawn, the card's editor keeps what was typed. */
  shown: boolean
  /** The card as the desk already holds it, drawn while the task's thread is read. */
  seed?: ControlCenterCardView
  /** The editor's own props, when the window stands in for the task editor's window. */
  given?: EditorProps
  /** The place for the tabs in the window's top bar. */
  tabSlot: HTMLElement | null
  onLayer: (layer: Layer) => void
  onClose: () => void
}) {
  const desk = useDesk()
  // Once read it stays, so the tab's count does not blink away on the card.
  const [wanted, setWanted] = useState(layer.tab !== 'card' || Boolean(layer.auto))
  if (layer.tab !== 'card' && !wanted) setWanted(true)
  const got = useTaskThread(layer.id, wanted)
  // Opened by a chip, with nothing known about the task: once its records are read, Review if it waits for the operator.
  const waits = got.data ? Boolean(got.data.active_card) : null
  useEffect(() => {
    if (layer.auto && waits !== null) onLayer({ ...layer, auto: false, tab: waits ? 'review' : layer.tab })
  // eslint-disable-next-line react-hooks/exhaustive-deps -- once, when the answer arrives
  }, [waits])
  const [metaOpen, setMetaOpen] = useState(false)
  // The editor is drawn when its tab is first opened and then stays, hidden under the other tabs:
  // an edit that is not saved yet survives a look at Review, at the thread or at a note.
  const [editing, setEditing] = useState(layer.tab === 'card')
  if (layer.tab === 'card' && !editing) setEditing(true)
  const thread = got.data
  const found = thread ? thread.active_card : seed ?? null
  const card = found && !desk.gone.has(`${found.task_id}:${found.submission_id}`) ? found : null
  const title = thread?.task_title ?? seed?.task_title ?? given?.existingTask?.title ?? layer.id
  const text = thread?.task_text ?? seed?.task_text ?? given?.existingTask?.description ?? ''
  const project = thread?.project ?? seed?.project ?? given?.existingTask?.project ?? ''
  const status = thread?.status ?? (given?.existingTask?.id === layer.id ? given.existingTask.status : undefined) ?? seed?.status ?? ''
  const team = thread ?? (given?.existingTask?.id === layer.id ? given.existingTask : undefined)
  const at = layer.siblings.indexOf(layer.id)
  // Something was typed into the card's editor and not saved: the arrows ask before they leave it behind.
  const [typed, setTyped] = useState(false)
  const [leaving, setLeaving] = useState<number | null>(null)
  const step = (by: number, sure = false) => {
    const next = layer.siblings[(at + by + layer.siblings.length) % layer.siblings.length]
    if (!next) return
    if (typed && !sure) setLeaving(by)
    else onLayer({ ...layer, id: next })
  }
  const meta = [thread?.lane ?? card?.lane, (thread?.priority_queue ?? card?.priority_queue)?.toUpperCase(), shortAgent(ownerNow(team ?? {}, card?.owner_agent ?? thread?.agent_state?.owner_agent ?? '')),
    card?.branch ?? thread?.agent_state?.branch, (card?.sha ?? thread?.agent_state?.sha ?? '').slice(0, 9)].filter(Boolean).join(' · ')
  return (
    <div className="flex flex-col min-w-0" {...(shown ? { 'data-window': layer.id, 'data-tab': layer.tab } : {})}>
      {shown && tabSlot && createPortal(
        <Segmented<TaskTab> label={t('Task view')} value={layer.tab} onChange={(tab) => onLayer({ ...layer, tab })} className="cc3-tabs"
          options={[['review', t('Review')], ['history', thread ? `${t('Task Thread')} · ${thread.entries.length}` : t('Task Thread')], ['card', t('Task card')]]} />, tabSlot)}
      {shown && <div className="flex flex-col gap-10 px-24 pt-12 pb-12 min-w-0">
        <div className="flex items-center gap-8 flex-wrap text-11 font-mono text-tertiary min-w-0">
          <span className="text-secondary">{layer.id}</span>
          {project && <ProjectMark code={project} />}
          {status && <span className="text-secondary" data-status={status}>{statusLabel(status)}</span>}
          {card?.packed_in_batch_note_id && <NtChip id={card.packed_in_batch_note_id} />}
          {meta && <button type="button" className="hover:text-primary" aria-expanded={metaOpen} onClick={() => setMetaOpen(!metaOpen)}>{t('Card details')} {metaOpen ? '▾' : '▸'}</button>}
          {metaOpen && <span data-meta>{meta}</span>}
          <span className="ml-auto flex items-center gap-6">
            {card && <AttentionSelect card={card} />}
            {layer.siblings.length > 1 && at >= 0 && (
              <>
                <Button variant="ghost" size="sm" className="!px-4" aria-label={t('Previous task')} title={t('Previous task')} iconLeft={<ChevronLeft size={14} />} onClick={() => step(-1)} />
                <span className="tabular">{at + 1} / {layer.siblings.length}</span>
                <Button variant="ghost" size="sm" className="!px-4" aria-label={t('Next task')} title={t('Next task')} iconLeft={<ChevronRight size={14} />} onClick={() => step(1)} />
              </>
            )}
          </span>
        </div>
        {leaving !== null && (
          <Confirm text={t('The edit of {id} is not saved. Another task opens without it.', { id: layer.id })} action={t('Go without saving')}
            onYes={() => step(leaving, true)} onNo={() => setLeaving(null)} />
        )}
        {/* On its card the title and the text are the editor's own fields. */}
        {layer.tab !== 'card' && <h2 className="m-0 text-20 font-semibold text-primary break-words">{title}</h2>}
        {layer.tab !== 'card' && team && <TaskTeam task={team} onOpen={(id) => desk.openTask(id, 'card')} />}
        {layer.tab !== 'card' && <TaskText text={text} />}
      </div>}
      <div className="px-24 pb-16 min-w-0" data-tabpanel={layer.tab}>
        {shown && layer.tab !== 'card' && got.isPending && !seed && <p className="m-0 text-13 text-tertiary" role="status">{t('Loading the task…')}</p>}
        {shown && layer.tab !== 'card' && got.isError && !seed && <p className="m-0 text-13 text-secondary" role="alert">{t('The task\'s records could not be read.')}</p>}
        {shown && layer.tab === 'review' && (thread || seed) && <Review card={card} thread={thread} />}
        {shown && layer.tab === 'history' && thread && <History thread={thread} />}
        {editing && (
          <div hidden={!shown || layer.tab !== 'card'}
            // A search box inside the card (the milestone list, the projects) looks for something; it edits nothing.
            onInput={(event) => { if (!(event.target as HTMLElement).closest('input[type="search"]')) setTyped(true) }}>
            <CardTab taskId={layer.id} given={given?.existingTask?.id === layer.id ? given : undefined} onClose={onClose} onKept={() => { setTyped(false); setLeaving(null) }} />
          </div>
        )}
      </div>
      {shown && card && layer.tab === 'review' && <Foot card={card} />}
    </div>
  )
}

const keyOf = (layer: Layer) => `${layer.kind}:${layer.id}`

/** The window over the page for a host that keeps the stack of views. */
export function Overlay({ stack, onStack, cardOf, batchOf, given }: {
  stack: Layer[]
  onStack: (stack: Layer[]) => void
  cardOf?: (taskId: string) => ControlCenterCardView | undefined
  batchOf?: (noteId: string) => ControlCenterBatchView | undefined
  given?: EditorProps
}) {
  const desk = useDesk()
  const inside = useRef<HTMLDivElement>(null)
  const [tabSlot, setTabSlot] = useState<HTMLElement | null>(null)
  const scrolls = useRef(new Map<string, number>())
  const top = stack.at(-1)!
  const below = stack.at(-2)
  const topKey = keyOf(top)
  // On its card the window is named by the editor's own heading, as the editor's window was.
  const onCard = top.kind === 'task' && top.tab === 'card'
  const scroller = () => inside.current?.closest<HTMLElement>('[role="dialog"]') ?? null
  const go = (next: Layer[]) => {
    const box = scroller()
    if (box) scrolls.current.set(topKey, box.scrollTop)
    onStack(next)
  }
  // A new view goes on top. One that is already in the stack comes to the top; the tasks that stood over it stay
  // under it, since their cards may hold an edit that is not saved yet, and a note there is closed.
  const push = (layer: Layer) => {
    const at = stack.findIndex((x) => keyOf(x) === keyOf(layer))
    go(at >= 0 ? [...stack.slice(0, at), ...stack.slice(at + 1).filter((x) => x.kind === 'task'), layer] : [...stack, layer])
  }
  useLayoutEffect(() => {
    const box = scroller()
    if (box) box.scrollTop = scrolls.current.get(topKey) ?? 0
  }, [topKey])

  const nested = useMemo<Desk>(() => ({
    ...desk,
    openTask: (id, asked = 'review') => {
      const batch = top.kind === 'note' ? batchOf?.(top.id) : undefined
      const siblings = batch ? batch.sections.map((s) => s.task_id) : top.kind === 'task' && top.siblings.includes(id) ? top.siblings : [id]
      push({ kind: 'task', id, ...tabOf(asked, Boolean(cardOf?.(id))), siblings })
    },
    openNote: (id) => push({ kind: 'note', id }),
  // eslint-disable-next-line react-hooks/exhaustive-deps -- push reads the stack of this render
  }), [desk, stack])

  return (
    <Modal {...(onCard ? { labelledBy: 'task-modal-title' } : { label: top.id })} tone="window" width="w-[920px]" padding="p-0" className="cc3-window" top
      onClose={() => go(stack.slice(0, -1))} onBackdrop={() => onStack([])}>
      <DeskProvider value={nested}>
        <SurfaceTaskOpener value={(id) => nested.openTask(id, 'auto')}>
          <div ref={inside} className="flex flex-col min-w-0" data-overlay={topKey} data-depth={stack.length}>
            <div className="cc3-wintop">
              {below && (
                <Button variant="ghost" size="sm" iconLeft={<ArrowLeft size={12} />} data-back onClick={() => go(stack.slice(0, -1))}>{t('Back to {id}', { id: below.id })}</Button>
              )}
              {/* The tabs of the task in view, drawn here by its TaskView. */}
              <div ref={setTabSlot} className="cc3-tabslot" hidden={top.kind !== 'task'} />
              <span className="flex-1" />
              <Button variant="ghost" size="sm" className="!px-4" aria-label={t('Close')} title={t('Close')} iconLeft={<X size={14} />} onClick={() => onStack([])} />
            </div>
            {/* A task under a note stays in place, undrawn, so its card's editor keeps an edit that is not saved yet. */}
            {stack.map((layer, i) => (layer.kind === 'task'
              ? (
                <div key={keyOf(layer)} hidden={layer !== top}>
                  <TaskView layer={layer} shown={layer === top} seed={cardOf?.(layer.id)} given={given} tabSlot={tabSlot}
                    onLayer={(next) => go([...stack.slice(0, i), next, ...stack.slice(i + 1)])} onClose={() => onStack([])} />
                </div>
              )
              : layer === top && <NoteWindow key={keyOf(layer)} id={layer.id} batch={batchOf?.(layer.id)} />))}
          </div>
        </SurfaceTaskOpener>
      </DeskProvider>
    </Modal>
  )
}

/** The board's phase dot leaves `<task id>:review` or `<task id>:history` here before it opens the window. */
export const INITIAL_TAB_KEY = 'sp.taskWindow.initialTab'

/** The tab asked for this task by whoever opened the window, read once. */
function askedTab(taskId: string): TaskTab | null {
  try {
    const asked = sessionStorage.getItem(INITIAL_TAB_KEY)
    if (!asked?.startsWith(`${taskId}:`)) return null
    sessionStorage.removeItem(INITIAL_TAB_KEY)
    const tab = asked.slice(taskId.length + 1)
    return tab === 'review' || tab === 'history' || tab === 'card' ? tab : null
  } catch { return null }
}

/**
 * The task window for every page outside the Control Center, in place of the
 * task editor's own window. It opens on the tab asked for (the board's phase
 * dot); a chip in a note or a chat opens on Review when the task waits for
 * the operator; anything else opens on the task's card.
 */
export default function TaskWindow({ origin, ...props }: EditorProps & { origin: 'board' | 'chip' }) {
  const task = props.existingTask!
  const state = useDeskState()
  const [stack, setStack] = useState<Layer[]>(() => {
    // A handover from before the agent board has no agent state: its pending report says the same.
    const waits = task.agent_state ? task.agent_state.agent_status === 'review' : hasPendingHandover(task)
    const tab = askedTab(task.id) ?? (origin === 'chip' && waits ? 'review' : 'card')
    return [{ kind: 'task', id: task.id, tab, siblings: [task.id] }]
  })
  const close = (next: Layer[]) => { if (next.length) setStack(next); else props.onClose() }
  const desk = useMemo<Desk>(() => ({
    ...state, view: 'my', detailed: true, ticked: new Set<string>(), toggleTick: () => undefined, canTick: () => false,
    openTask: (id, asked = 'review') => setStack([{ kind: 'task', id, ...tabOf(asked, false), siblings: [id] }]),
    openNote: (id) => setStack((s) => [...s, { kind: 'note', id }]),
  }), [state])
  return (
    <DeskProvider value={desk}>
      <Overlay stack={stack} onStack={close} given={props} />
    </DeskProvider>
  )
}
