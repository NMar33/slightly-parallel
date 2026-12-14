/**
 * The cards of the grid. A task's card shows what is asked of the operator —
 * the question with its options, the proposal, the delivery — and the moves.
 * A summary note is a compact card: its name, a line or two, its tasks with
 * what is decided; it is read in the note's window.
 */

import { GripVertical } from 'lucide-react'

import { Button } from '../../components/primitives/Button'
import { t } from '../../i18n/scope/handover'
import { nodeKey, shortAgent, type ControlCenterBatchSectionView, type ControlCenterBatchView, type ControlCenterCardView, type HumanAttention } from './contract'
import { NtChip, PRIMARY_WORD, TkChip, useDesk, useNodeComment } from './desk'
import { CardFace } from './ExpandedRow'
import { Decide, useBatchMoves } from './ReadyToClose'

export function AttentionSelect({ card }: { card: ControlCenterCardView }) {
  const desk = useDesk()
  return (
    <select value={card.effective_human_attention} aria-label={t('Attention level')} title={t('Attention level')} disabled={desk.busy}
      onChange={(e) => void desk.decide(card, 'set_attention', { human_attention: e.target.value as HumanAttention })}
      className="h-24 rounded-input border border-border-default bg-surface px-4 text-11 font-mono text-secondary cursor-pointer">
      <option value="critical">Critical</option><option value="may_need">May need</option><option value="internal">Internal</option>
    </select>
  )
}

export function TaskCard({ card, full }: { card: ControlCenterCardView; full: boolean }) {
  const desk = useDesk()
  const comment = useNodeComment({ taskId: card.task_id, submission_id: card.submission_id, target_key: nodeKey.card(card.task_id), target_label: t('The whole card') })
  return (
    <article className="cc3-card" data-card={card.task_id} data-stage={card.stage}>
      <div className="flex items-center gap-6 flex-wrap min-w-0">
        <span draggable className="cc3-grip" title={t('Drag to another row to change the attention level')}
          onDragStart={(e) => { e.dataTransfer.setData('text/cc3-task', card.task_id); e.dataTransfer.effectAllowed = 'move' }}>
          <GripVertical size={12} aria-hidden />
        </span>
        <TkChip id={card.task_id} />
        <span className="text-10 font-mono text-tertiary">{card.priority_queue.toUpperCase()}</span>
        {card.ball === 'coordinator' && <span className="text-10 font-mono text-secondary">{t('for the coordinator')}</span>}
        {card.packed_in_batch_note_id && <NtChip id={card.packed_in_batch_note_id}>{t('in the summary')}</NtChip>}
        <span className="ml-auto text-10 font-mono text-tertiary truncate">{[shortAgent(card.owner_agent), card.role, card.updated_at.slice(5, 16).replace('T', ' ')].filter(Boolean).join(' · ')}</span>
        {desk.view === 'coordinator' && !card.packed_in_batch_note_id && (
          <label className="inline-flex items-center gap-4 text-11 font-mono text-secondary cursor-pointer">
            <input type="checkbox" checked={desk.ticked.has(card.task_id)} disabled={!desk.canTick(card)} onChange={() => desk.toggleTick(card.task_id)} className="accent-[var(--brand)]"
              title={desk.canTick(card) ? undefined : t('A summary holds cards of one project in one phase')} />
            {t('to a summary')}
          </label>
        )}
      </div>
      <CardFace card={card} full={full} />
      {comment.panel}
      <div className="flex items-center gap-6 min-w-0">
        <div className="flex-1 min-w-0"><Decide card={card} /></div>
        <AttentionSelect card={card} />
        {comment.button}
      </div>
    </article>
  )
}

/** One line of a summary's task on the grid: decided or not, the chip, what it is about. */
function BatchRow({ section, open, full }: { section: ControlCenterBatchSectionView; open: boolean; full: boolean }) {
  const about = section.card?.headline || section.card?.choices[0]?.prompt || section.task_title
  return (
    <li className="flex flex-col gap-2 min-w-0" data-row={section.task_id}>
      <div className="flex items-baseline gap-6 min-w-0">
        <span aria-hidden className={`w-10 shrink-0 text-11 font-mono ${open ? 'text-tertiary' : 'text-brand'}`}>{open ? '·' : '✓'}</span>
        <TkChip id={section.task_id} />
        <span className={`flex-1 min-w-0 truncate text-12 ${open ? 'text-primary' : 'text-tertiary'}`}>{about}</span>
        {!open && section.resolution_label && <span className="shrink-0 text-10 font-mono text-tertiary">{section.resolution_label}</span>}
      </div>
      {full && open && section.card?.summary_md && <p className="m-0 pl-16 text-12 text-secondary break-words line-clamp-2">{section.card.summary_md}</p>}
    </li>
  )
}

export function BatchCard({ batch, open, full }: { batch: ControlCenterBatchView; open: ControlCenterBatchSectionView[]; full: boolean }) {
  const desk = useDesk()
  const moves = useBatchMoves(batch, open)
  const openIds = new Set(open.map((s) => s.task_id))
  const total = batch.sections.length
  return (
    <article className="cc3-card" data-card={batch.note_id} data-stage={batch.stage}>
      <div className="flex items-center gap-6 flex-wrap min-w-0">
        <NtChip id={batch.note_id} />
        <span className="text-10 font-mono text-tertiary tabular" data-progress={batch.note_id}>✓ {total - open.length} / {total}</span>
        <span className="ml-auto text-10 font-mono text-tertiary truncate">{batch.updated_at.slice(5, 16).replace('T', ' ')}</span>
      </div>
      <button type="button" className="text-left text-13 font-semibold text-primary break-words hover:text-brand" onClick={() => desk.openNote(batch.note_id)}>{batch.title}</button>
      {batch.summary && <p className={`m-0 text-12 text-secondary break-words ${full ? '' : 'line-clamp-2'}`}>{batch.summary}</p>}
      <ul className="m-0 p-0 list-none flex flex-col gap-4">
        {batch.sections.map((section) => <BatchRow key={section.task_id} section={section} open={openIds.has(section.task_id)} full={full} />)}
      </ul>
      <div className="flex items-center gap-6 flex-wrap border-t border-border-subtle pt-6">
        <Button variant="secondary" size="sm" onClick={() => desk.openNote(batch.note_id)}>{t('Open note')}</Button>
        <Button variant="primary" size="sm" disabled={desk.busy} onClick={moves.decideAll}>{t('{action}: all {n}', { action: PRIMARY_WORD[batch.stage], n: open.length })}</Button>
      </div>
    </article>
  )
}
