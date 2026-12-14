/**
 * The moves that close a card: the column's main move, the ways to put the
 * task aside, the way back to the agent, and the comments sent on their own.
 * A summary has the same main move for all its open tasks at once.
 */

import { useState } from 'react'

import { Button } from '../../components/primitives/Button'
import { t } from '../../i18n/scope/handover'
import { nodeKey, primaryAction, type ControlCenterBatchSectionView, type ControlCenterBatchView, type ControlCenterCardView, type QueuePriority } from './contract'
import { PRIMARY_WORD, useDesk } from './desk'

const SMALL = 'h-24 px-6 text-11 font-mono text-secondary hover:bg-hover hover:text-primary border-l border-border-default'
const QUEUES: QueuePriority[] = ['p1', 'p2', 'p3']

/** `here`: the task is already open in the window, so no link to its details. `noteId`: the card is read inside that summary. */
export function Decide({ card, small = false, here = false, noteId }: { card: ControlCenterCardView; small?: boolean; here?: boolean; noteId?: string }) {
  const desk = useDesk()
  const [returning, setReturning] = useState(false)
  const [reason, setReason] = useState('')
  const waiting = desk.draftsOf(card.task_id, card.submission_id).length
  const stage = card.stage
  if (returning) {
    return (
      <form className="flex items-center gap-6 flex-wrap" onSubmit={(e) => { e.preventDefault(); void desk.decide(card, 'send_back', reason.trim() ? { comment: reason.trim() } : {}, noteId) }}>
        <input autoFocus value={reason} maxLength={500} aria-label={t('Reason for sending back')} placeholder={t('Reason for sending back')}
          onChange={(e) => setReason(e.target.value)} onKeyDown={(e) => { if (e.key === 'Escape') { e.stopPropagation(); setReturning(false) } }}
          className="flex-1 min-w-[160px] h-24 rounded-input border border-border-default bg-base px-8 text-12 text-primary" />
        <Button type="submit" variant="primary" size="sm" disabled={desk.busy}>Send back → Doing</Button>
        <Button variant="ghost" size="sm" onClick={() => setReturning(false)}>{t('Cancel')}</Button>
      </form>
    )
  }
  return (
    <div className="flex items-center gap-6 flex-wrap" data-actions={card.task_id}>
      <Button variant="primary" size="sm" disabled={desk.busy} onClick={() => void desk.decide(card, primaryAction(stage), {}, noteId)}>{PRIMARY_WORD[stage]}</Button>
      {stage === 'to_accept' && <Button variant="secondary" size="sm" disabled={desk.busy} onClick={() => setReturning(true)}>Send back</Button>}
      {stage !== 'to_accept' && (
        <span className="inline-flex items-center shrink-0 rounded-input border border-border-default overflow-hidden" role="group" aria-label={t('Leave in To do')}>
          <span className="px-6 text-11 font-mono text-tertiary whitespace-nowrap">{stage === 'doing_blocked' ? 'Pause → To do' : 'To do'}</span>
          {QUEUES.map((priority) => (
            <button key={priority} type="button" className={SMALL} disabled={desk.busy} title={t('Leave in the To do queue: {p}', { p: priority.toUpperCase() })}
              onClick={() => void desk.decide(card, 'pause_to_todo', { priority }, noteId)}>{priority.toUpperCase()}</button>
          ))}
        </span>
      )}
      {stage !== 'to_accept' && <Button variant="ghost" size="sm" disabled={desk.busy} onClick={() => void desk.decide(card, 'pause_to_todo', { think: true }, noteId)}>#think</Button>}
      {stage === 'to_launch' && card.face === 'proposal' && !small && (
        <Button variant="ghost" size="sm" disabled={desk.busy} onClick={() => void desk.decide(card, 'archive_proposal', {}, noteId)}>Archive</Button>
      )}
      <span className="flex-1" />
      {waiting > 0 && (
        <Button variant="secondary" size="sm" disabled={desk.busy} onClick={() => void desk.sendComments(card.task_id, { noteId, submissionId: card.submission_id })}>{t('Send comments ({n})', { n: waiting })}</Button>
      )}
      {stage === 'to_accept' && card.has_details && !here && <Button variant="ghost" size="sm" onClick={() => desk.openTask(card.task_id, 'review')}>{t('Details')} ▸</Button>}
      {stage === 'to_accept' && !card.has_details && (card.detail_requested_at
        ? <span className="text-11 font-mono text-tertiary">{t('details requested')}</span>
        : <Button variant="ghost" size="sm" disabled={desk.busy} onClick={() => void desk.sendComments(card.task_id, { requestDetails: true, noteId, submissionId: card.submission_id })}>{t('Request details')}</Button>)}
    </div>
  )
}

/** A summary's moves over all its open tasks: the phase's main move, or its own comment sent to each. */
export function useBatchMoves(batch: ControlCenterBatchView, open: ControlCenterBatchSectionView[]) {
  const desk = useDesk()
  const cards = open.map((s) => s.card!)
  const own = desk.draft({ taskId: '', target_key: nodeKey.batch(batch.note_id) }).trim()
  return {
    own,
    decideAll: () => void desk.decideMany(cards, primaryAction(batch.stage), batch.note_id),
    commentAll: async () => { for (const card of cards) await desk.sendComments(card.task_id, { noteId: batch.note_id, submissionId: card.submission_id }) },
  }
}
