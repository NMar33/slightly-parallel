import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'

import { scoped } from '../../i18n'
import { ServerNoteEnv } from '../notes/page/ServerEnv'
import { KEY, toNote, useNotesFeed, type Feed } from '../notes/page/data'
import { CheckRow } from '../notes/render/blocks'
import { CommentSection } from '../notes/render/comments'
import { isTicked, useNoteEnv } from '../notes/render/env'
import { blocksOf, type CheckItem } from '../notes/render/model'
import { normalizeStatus } from '../project/kanban/model'
import { acceptReview, type ReviewSelection } from '../project/kanban/reviewActions'

const { t } = scoped('handover')
const CLOSE_SECTION = /^(?:Ready to close\?|Сделано\s*[—–-]\s*закрыть\?)(?:\s*\(\d+\))?$/i
type Candidate = { task: string; check: CheckItem; selection: ReviewSelection }

function reviewCandidates(feed: Feed) {
  const reviews = feed.notes.filter(note => note.kind === 'review' && !note.replaced_by && !note.archived_at)
    .sort((a, b) => b.updated.localeCompare(a.updated))
  for (const review of reviews) {
    const section = toNote(review).sections.find(part => CLOSE_SECTION.test(part.title))
    if (!section) continue
    const candidates = new Map<string, Candidate>()
    for (const block of blocksOf(section.blocks)) {
      if (block.type !== 'check') continue
      for (const check of block.items) {
        const task = /^\s*(tk_[a-f0-9]{8})\b/i.exec(check.text)?.[1]
        const entity = task ? feed.entities[task] : undefined
        if (!task || !entity?.review || candidates.has(task)) continue
        const status = normalizeStatus(entity.status)
        if (status !== 'done' && status !== 'done-archived' && entity.status !== 'archived') {
          candidates.set(task, { task, check, selection: { status: entity.status, report: entity.review } })
        }
      }
    }
    return { review, section: section.title, candidates: [...candidates.values()] }
  }
  return null
}

function Batch({ review, section, candidates, onBusy }: NonNullable<ReturnType<typeof reviewCandidates>> & {
  onBusy: (busy: boolean) => void
}) {
  const qc = useQueryClient()
  const { marks } = useNoteEnv()
  const [snapshot] = useState(candidates)
  const [accepted, setAccepted] = useState<Set<string>>(new Set())
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const rows = snapshot.filter(row => !accepted.has(row.task))
  const selected = rows.filter(({ check }) => isTicked(marks, check.id, check.done))

  async function apply() {
    if (busy || !selected.length) return
    setBusy(true)
    onBusy(true)
    setErrors({})
    try {
      for (const row of selected) {
        try {
          await acceptReview(row.task, row.selection, true)
          setAccepted(previous => new Set(previous).add(row.task))
        } catch (err) {
          const message = err instanceof Error ? err.message : String(err)
          setErrors(previous => ({ ...previous, [row.task]: message }))
        }
      }
    } finally {
      setBusy(false)
      onBusy(false)
      void qc.invalidateQueries({ queryKey: ['lens'] })
      void qc.invalidateQueries({ queryKey: KEY })
    }
  }

  return (
    <>
      <div className="hv-scroll">
        <article className="hv-paper">
          <h1>{t('Ready to close?')}</h1>
          <p className="hv-muted">{review.title}</p>
          {rows.length === 0 && <p>{t('No review candidates remain.')}</p>}
          <CommentSection.Provider value={section}>
            <fieldset disabled={busy} className="hv-batch">
              {rows.map(row => <div key={row.task}>
                <ul><CheckRow item={row.check} /></ul>
                {errors[row.task] && <p role="alert">{row.task} · {errors[row.task]}</p>}
              </div>)}
            </fieldset>
          </CommentSection.Provider>
        </article>
      </div>
      <footer className="hv-verdict">
        <span role="status">{accepted.size > 0 ? t('Accepted {n}', { n: accepted.size }) : ''}</span>
        <button type="button" className="hv-primary" disabled={busy || selected.length === 0} onClick={() => void apply()}>
          {t('Apply selected ({n})', { n: selected.length })}
        </button>
      </footer>
    </>
  )
}

export function ReadyToClose({ onBusy }: { onBusy: (busy: boolean) => void }) {
  const feed = useNotesFeed({ reviewCandidates: true })
  const result = feed.data ? reviewCandidates(feed.data) : null
  return (
    <main className="hv-main">
      {feed.isPending && <p className="hv-notice" role="status">{t('Loading review notes…')}</p>}
      {feed.isError && <p className="hv-notice" role="alert">{t('Could not load the review notes.')}</p>}
      {feed.data && !result && <p className="hv-notice">{t('No Ready to close review note.')}</p>}
      {result && <ServerNoteEnv feed={feed.data}><Batch key={result.review.id} {...result} onBusy={onBusy} /></ServerNoteEnv>}
    </main>
  )
}
