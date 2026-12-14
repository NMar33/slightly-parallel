/**
 * What one card says when it is read: its questions with their options, or
 * the result — the summary, what changed, the proof, the leftovers. Every
 * node carries a comment of its own. The grid, a summary's window and the
 * task window all draw a card with this.
 */

import { Segmented } from '../../components/Segmented'
import { t } from '../../i18n/scope/handover'
import { NoteText } from '../notes/render/blocks'
import { brief, nodeKey, type ChoiceQuestionView, type ControlCenterCardView, type HandoverItemView, type LeftoverResolution } from './contract'
import { useDesk, useNodeComment } from './desk'

export function QuestionBlock({ card, q, index, many }: { card: ControlCenterCardView; q: ChoiceQuestionView; index: number; many: boolean }) {
  const desk = useDesk()
  const comment = useNodeComment({ taskId: card.task_id, submission_id: card.submission_id, target_key: nodeKey.question(q.question_id), target_label: brief(q.prompt) })
  const picked = desk.picked(card, q)
  return (
    <div className="flex flex-col gap-4 min-w-0" data-question={q.question_id}>
      <div className="flex items-start gap-6 min-w-0">
        {many && <span className="font-mono text-11 text-tertiary mt-[2px] shrink-0">Q{index + 1}</span>}
        <p className="m-0 flex-1 min-w-0 text-13 font-medium text-primary break-words">{q.prompt}</p>
        {comment.button}
      </div>
      <div className="flex flex-col gap-2" role={q.multi ? 'group' : 'radiogroup'} aria-label={q.prompt}>
        {q.options.map((option, i) => {
          const on = picked.includes(i)
          return (
            <button key={i} type="button" role={q.multi ? 'checkbox' : 'radio'} aria-checked={on} onClick={() => desk.pick(card, q, i)}
              className={`text-left flex items-start gap-6 rounded-input border px-6 py-4 text-12 transition-colors ${
                on ? 'border-brand bg-brand-glow text-primary' : 'border-border-subtle text-secondary hover:bg-hover hover:text-primary'}`}>
              <span aria-hidden className={`cc3-mark ${q.multi ? 'cc3-mark-box' : ''} ${on ? 'is-on' : ''}`} />
              <span className="min-w-0 flex-1">{option}</span>
              {q.recommended_idx === i && <span className="shrink-0 text-10 font-mono text-brand mt-[1px]">{t('agent recommends')}</span>}
            </button>
          )
        })}
      </div>
      {comment.panel}
    </div>
  )
}

/** A leftover of the delivery: ticked, it becomes a new task on Accept — in To do, or marked #think. */
export function LeftoverRow({ card, item }: { card: ControlCenterCardView; item: HandoverItemView }) {
  const desk = useDesk()
  const comment = useNodeComment({ taskId: card.task_id, submission_id: card.submission_id, target_key: nodeKey.leftover(item.item_id), target_label: t('Leftover: {text}', { text: brief(item.text, 48) }) })
  const fate = desk.leftover(card, item.item_id)
  return (
    <li className="flex flex-col gap-4 min-w-0" data-leftover={item.item_id}>
      <div className="flex items-start gap-6 min-w-0">
        <input type="checkbox" checked={fate !== 'none'} aria-label={item.text} onChange={(e) => desk.setLeftover(card, item.item_id, e.target.checked ? 'new_task' : 'none')}
          className="mt-[3px] h-14 w-14 shrink-0 accent-[var(--brand)] cursor-pointer" />
        <span className={`flex-1 min-w-0 text-12 break-words ${fate !== 'none' ? 'text-primary' : 'text-secondary'}`}>{item.text}</span>
        {fate !== 'none' && (
          <Segmented<Exclude<LeftoverResolution, 'none'>> label={t('Where the leftover goes')} shape="pill" value={fate} onChange={(to) => desk.setLeftover(card, item.item_id, to)}
            options={[['new_task', 'To do', t('A new task in To do')], ['think_task', '#think', t('A new task marked #think')]]} />
        )}
        {comment.button}
      </div>
      {comment.panel}
    </li>
  )
}

export const openLeftovers = (card: ControlCenterCardView) => card.leftovers.filter((item) => item.item_kind === 'leftover' && item.status === 'open')

/** `full` adds what changed and the proof under the summary (Detailed, the cell focus, the windows). */
export function CardFace({ card, full }: { card: ControlCenterCardView; full: boolean }) {
  const { openTask } = useDesk()
  const leftovers = openLeftovers(card)
  return (
    <>
      {card.choices.map((q, i) => <QuestionBlock key={q.question_id} card={card} q={q} index={i} many={card.choices.length > 1} />)}
      {card.headline && (card.face !== 'question' || card.choices.length === 0) && (
        <p className="m-0 text-13 font-medium text-primary break-words">
          <button type="button" className="text-left hover:text-brand" onClick={() => openTask(card.task_id, 'review')}>{card.headline}</button>
        </p>
      )}
      {card.summary_md && <div className="cc3-md" data-summary><NoteText text={card.summary_md} density="compact" /></div>}
      {full && card.before_after && (card.before_after.before || card.before_after.after) && (
        <p className="m-0 text-12 text-primary break-words border-l border-border-strong pl-8">
          {card.before_after.before}{card.before_after.before && card.before_after.after ? ' → ' : ''}{card.before_after.after}
        </p>
      )}
      {full && card.evidence.length > 0 && (
        <p className="m-0 text-11 font-mono text-tertiary break-words">{card.evidence.map((fact) => `${fact.label} ${fact.value}`.trim()).join(' · ')}</p>
      )}
      {leftovers.length > 0 && (
        <ul className="m-0 p-0 list-none flex flex-col gap-4" aria-label={t('Leftovers')}>
          {leftovers.map((item) => <LeftoverRow key={item.item_id} card={card} item={item} />)}
        </ul>
      )}
    </>
  )
}
