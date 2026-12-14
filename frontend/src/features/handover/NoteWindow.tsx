/**
 * A note in the window over the page, read top to bottom. A summary of the
 * Control Center reads as one text: its opening, then a section per task
 * with the task's own cut of the note, its choices, leftovers, comments and
 * moves. Any other nt_ id is read from the server by the Notes page's reader.
 */

import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'

import { Button } from '../../components/primitives/Button'
import { LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/handover'
import { getJson } from '../../lib/getJson'
import { ServerNoteEnv } from '../notes/page/ServerEnv'
import { toNote, type WireNote } from '../notes/page/data'
import { NoteText } from '../notes/render/blocks'
import { ProjectMark } from '../notes/render/parts'
import { NoteRead } from '../notes/render/reader'
import { nodeKey, openSections, type ControlCenterBatchSectionView, type ControlCenterBatchView } from './contract'
import { PRIMARY_WORD, TaskText, TkChip, useDesk, useNodeComment } from './desk'
import { CardFace } from './ExpandedRow'
import { Decide, useBatchMoves } from './ReadyToClose'

function Section({ batch, section }: { batch: ControlCenterBatchView; section: ControlCenterBatchSectionView }) {
  const card = section.card!
  const comment = useNodeComment({ taskId: section.task_id, submission_id: card.submission_id, target_key: nodeKey.batchTask(batch.note_id, section.task_id), target_label: t('Section in {note}', { note: batch.note_id }), batch_note_id: batch.note_id })
  return (
    <section className="flex flex-col gap-8 min-w-0 border-t border-border-subtle pt-16" data-section={section.task_id}>
      <div className="flex items-center gap-8 min-w-0">
        <TkChip id={section.task_id} />
        <span className="text-13 font-medium text-primary truncate">{section.task_title}</span>
        <span className="ml-auto" />
        {comment.button}
      </div>
      <TaskText text={section.task_text} quiet />
      {section.slice_md && <div className="cc3-md" data-slice><NoteText text={section.slice_md} /></div>}
      <CardFace card={card} full />
      {comment.panel}
      <Decide card={card} small noteId={batch.note_id} />
    </section>
  )
}

export function Summary({ batch }: { batch: ControlCenterBatchView }) {
  const desk = useDesk()
  const [showDone, setShowDone] = useState(false)
  const open = openSections(batch, desk.gone)
  const openIds = new Set(open.map((s) => s.task_id))
  const done = batch.sections.filter((s) => !openIds.has(s.task_id))
  const moves = useBatchMoves(batch, open)
  const comment = useNodeComment({ taskId: '', target_key: nodeKey.batch(batch.note_id), target_label: t('The whole summary {note}', { note: batch.note_id }), batch_note_id: batch.note_id })
  return (
    <div className="flex flex-col min-w-0" data-window={batch.note_id}>
      <article className="cc3-note flex flex-col gap-16 px-32 pt-24 pb-24 min-w-0">
        <header className="flex flex-col gap-8 min-w-0">
          <div className="flex items-center gap-8 flex-wrap text-11 font-mono text-tertiary">
            <span className="text-secondary">{batch.note_id}</span>
            <ProjectMark code={batch.project} />
            <span className="tabular">✓ {done.length} / {batch.sections.length}</span>
          </div>
          <h2 className="m-0 text-24 font-semibold text-primary leading-tight break-words">{batch.title}</h2>
        </header>
        {(batch.intro_md || batch.summary) && <div className="cc3-md max-w-[72ch]" data-intro><NoteText text={batch.intro_md || batch.summary} /></div>}
        {done.length > 0 && (
          <div className="flex flex-col gap-4 text-11 font-mono text-tertiary" data-solved={batch.note_id}>
            <div className="flex items-center gap-8">
              <span>{t('✓ {done} of {all} decided', { done: done.length, all: batch.sections.length })}</span>
              <Button variant="text" size="bare" onClick={() => setShowDone(!showDone)}>{showDone ? t('hide') : t('show')}</Button>
            </div>
            {showDone && done.map((s) => (
              <span key={s.task_id} className="flex items-baseline gap-6 pl-8 min-w-0"><TkChip id={s.task_id} /><span className="truncate">{[s.task_title, s.resolution_label].filter(Boolean).join(' · ')}</span></span>
            ))}
          </div>
        )}
        {open.map((section) => <Section key={section.task_id} batch={batch} section={section} />)}
        {open.length === 0 && <p className="m-0 text-13 text-tertiary">{t('Everything in this summary is decided.')}</p>}
      </article>
      {open.length > 0 && (
        <footer className="cc3-foot" data-foot={batch.note_id}>
          {comment.panel}
          <div className="flex items-center gap-6 flex-wrap">
            <Button variant="primary" size="sm" disabled={desk.busy} onClick={moves.decideAll}>{t('{action}: all {n}', { action: PRIMARY_WORD[batch.stage], n: open.length })}</Button>
            <span className="flex-1" />
            {moves.own && <Button variant="secondary" size="sm" disabled={desk.busy} onClick={() => void moves.commentAll()}>{t('Send comment')}</Button>}
            {comment.button}
          </div>
        </footer>
      )}
    </div>
  )
}

/** A note that is not a summary of the desk: the server's, in the Notes page's reader. */
function ServerNote({ id }: { id: string }) {
  const got = useQuery({
    queryKey: ['notes', 'full', id],
    queryFn: ({ signal }) => getJson<WireNote>(`/api/notes/${encodeURIComponent(id)}/full`, signal),
    retry: false,
  })
  return (
    <div className="px-32 py-24 min-w-0" data-window={id}>
      {got.isPending && <p className="m-0 text-13 text-tertiary" role="status">{t('Loading the note…')}</p>}
      {got.isError && (
        <div className="flex flex-col gap-6">
          <span className={LABEL}>{id}</span>
          <p className="m-0 text-13 text-secondary">{t('The note could not be read.')}</p>
        </div>
      )}
      {got.data && <ServerNoteEnv feed={undefined} extraNote={got.data}><NoteRead note={toNote(got.data)} size="mid" /></ServerNoteEnv>}
    </div>
  )
}

export function NoteWindow({ id, batch }: { id: string; batch: ControlCenterBatchView | undefined }) {
  return batch ? <Summary batch={batch} /> : <ServerNote id={id} />
}
