import { persistJsonPref } from '../../lib/uiPrefs'
import { useEffect, useRef, useState, type CSSProperties, type FormEvent } from 'react'
import { createPortal } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { ImageZoom, type ZoomImage } from '../../components/ImageZoom'
import { Markdown } from '../../components/Markdown'
import { scoped } from '../../i18n'
import type { LensRow } from '../../lib/api'
import { getJson, postJson } from '../../lib/getJson'
import { formatStamp } from '../../utils/dateUtils'
import { ServerNoteEnv } from '../notes/page/ServerEnv'
import { toNote, useNoteVersionText, useNotesFeed } from '../notes/page/data'
import { Blocks } from '../notes/render/blocks'
import { CommentSection, CommentThread } from '../notes/render/comments'
import { hashOf, type Section } from '../notes/render/model'
import { normalizeStatus } from '../project/kanban/model'
import { acceptReview, reportStamp, useReviewQueue } from '../project/kanban/reviewActions'
import { SendBack, reviewKey, type ReviewTask } from '../project/kanban/SendBack'
import { ChangeItem, FilesItem, ItemCard, UnattributedFiles, type EvidenceItem, type WorkFile } from '../project/kanban/evidenceItems'
import { ReadyToClose } from './ReadyToClose'
import './handover.css'

const { t } = scoped('handover')
const READING_KEY = 'sp-handover-reading'
const SIZES = ['14', '16', '19', '22']
const WIDTHS = ['62ch', '76ch', '100%']
type Reading = { size: string; width: string }
type Pending = ReviewTask & { title: string; project: string; noteId: string; noteVersion: number }
type Evidence = { evidence: EvidenceItem[]; work?: { files?: WorkFile[]; unattributed?: Array<{ path: string }>; commit_list?: Array<{ sha: string; subject: string }> } }

function loadReading(): Reading {
  try {
    const saved = JSON.parse(localStorage.getItem(READING_KEY) ?? '{}')
    return {
      size: SIZES.includes(saved?.size) ? saved.size : '16',
      width: WIDTHS.includes(saved?.width) ? saved.width : '76ch',
    }
  } catch { return { size: '16', width: '76ch' } }
}

function pending(rows: LensRow[]): Pending[] {
  return rows.flatMap((r) => {
    const status = normalizeStatus(r.status)
    if (r.archived_at || status === 'done' || status === 'done-archived') return []
    return [{
      id: String(r.id), title: String(r.title || r.id), project: String(r.project ?? ''), status: String(r.status ?? ''),
      handover_note_id: String(r.handover_note_id ?? ''), handover_note_version: String(r.handover_note_version ?? ''),
      agent_done_by: String(r.agent_done_by ?? ''), agent_done_at: String(r.agent_done_at ?? ''),
      agent_done_note: String(r.agent_done_note ?? ''), noteId: r.agent_done_by ? String(r.handover_note_id ?? '') : '',
      noteVersion: Number(r.handover_note_version ?? 0),
    }]
  })
}

const headings = { 'What was done': () => t('What was done'), 'Not promised': () => t('Not promised'),
  Evidence: () => t('Evidence'), Questions: () => t('Questions') }

function EvidenceShots({ images }: { images: ZoomImage[] }) {
  const [shot, setShot] = useState<number | null>(null)
  return (
    <>
      {images.map((image, index) => (
        <figure key={image.url}>
          <button type="button" className="hv-shot" onClick={() => setShot(index)} aria-label={t('Open {image} large', { image: image.label })}>
            <img src={image.url} alt={image.label} loading="lazy" />
          </button>
          <figcaption>{image.label}</figcaption>
        </figure>
      ))}
      {shot !== null && createPortal(<ImageZoom images={images} index={shot} onIndex={setShot} onClose={() => setShot(null)} />, document.body)}
    </>
  )
}

function ReportSection({ noteId, section }: { noteId: string; section: Section }) {
  const heading = headings[section.title as keyof typeof headings]?.() ?? section.title
  return (
    <CommentSection.Provider value={section.title}>
      <CommentThread noteId={noteId} item={noteId + ':s:' + hashOf(section.title)} label={heading}>
        {(button, panel) => <><div className="hv-section-title"><h2>{heading}</h2>{button}</div>{panel}</>}
      </CommentThread>
      {section.blocks.length > 0 ? <Blocks blocks={section.blocks} /> : <p className="hv-muted">—</p>}
    </CommentSection.Provider>
  )
}

function Report({ task, reading, onReading, commentTarget }: {
  task: Pending; reading: Reading; onReading: (value: Reading) => void
  commentTarget: React.RefObject<HTMLDivElement>
}) {
  const feed = useNotesFeed({ task: task.id }, !!task.noteId)
  const wire = feed.data?.notes.find(n => n.id === task.noteId)
  const wanted = wire && task.noteVersion > 0 && task.noteVersion !== wire.versions ? task.noteVersion : null
  const version = useNoteVersionText(task.noteId, wanted)
  const note = wire && !wanted ? toNote(wire) : version.data ? toNote(version.data) : null
  const proof = useQuery({
    queryKey: ['tasks', 'evidence', task.id],
    queryFn: ({ signal }) => getJson<Evidence>('/api/tasks/' + encodeURIComponent(task.id) + '/evidence', signal),
  })
  const evidence = proof.data?.evidence ?? []
  const written = evidence.filter(item => item.kind !== 'image')
  const images = evidence.flatMap(item => item.kind === 'image' && item.url
    ? [{ url: item.url, label: item.title || t('Evidence image') }] : [])
  const commits = proof.data?.work?.commit_list ?? []
  const files = proof.data?.work?.files ?? []
  const proofSection = note?.sections.find(section => section.title === 'Evidence')
  return (
    <ServerNoteEnv feed={feed.data}>
      <article className="hv-paper">
        <div className="hv-meta"><span>{task.project} / {task.id}</span><span>{formatStamp(task.agent_done_at)}</span></div>
        <h1>{task.title}</h1>
        <div className="hv-by">{task.agent_done_by}</div>
        <div className="hv-reading" ref={commentTarget}>
          <label>{t('Text size')} <select value={reading.size} onChange={e => onReading({ ...reading, size: e.target.value })}>
            {SIZES.map(n => <option key={n} value={n}>{n} px</option>)}
          </select></label>
          <label>{t('Width')} <select value={reading.width} onChange={e => onReading({ ...reading, width: e.target.value })}>
            {WIDTHS.map((w, i) => <option key={w} value={w}>{[t('Narrow'), t('Standard'), t('Full')][i]}</option>)}
          </select></label>
          {note && <CommentThread noteId={note.id}>{(button, panel) => <>{button}{panel}</>}</CommentThread>}
        </div>
        <div className="hv-sections">
          <div className="hv-report-text">
            {note ? note.sections.filter(s => s !== proofSection).map(section => (
              <section key={section.id}><ReportSection noteId={note.id} section={section} /></section>
            )) : (
              <section>
                <h2>{t('What was done')}</h2>
                <p className="hv-legacy">{task.agent_done_note || '—'}</p>
                {(feed.isError || version.isError) && <p role="alert">{t('Could not open the report note.')}</p>}
              </section>
            )}
          </div>
          <aside className="hv-proof" aria-label={t('Evidence')}>
            {note && proofSection ? <ReportSection noteId={note.id} section={proofSection} /> : <h2>{t('Evidence')}</h2>}
            {proof.isError && <p role="alert">{t('Could not load task evidence.')}</p>}
            {commits.length > 0 && <ul>{commits.map(c => <li key={c.sha}><code>{c.sha}</code> {c.subject}</li>)}</ul>}
            {files.length > 0 && <section>
              <h3>{t('Changed files')}</h3>
              <ul>{files.map(file => <li key={file.path}><code>{file.path}</code></li>)}</ul>
            </section>}
            <UnattributedFiles files={proof.data?.work?.unattributed ?? []} />
            {written.map(item => {
              if (item.kind === 'files') return <FilesItem key={item.id} item={item} />
              if (item.kind === 'change') return <ChangeItem key={item.id} item={item} />
              return <ItemCard key={item.id} item={item}><Markdown text={item.body} /></ItemCard>
            })}
            {images.length > 0 && <EvidenceShots images={images} />}
          </aside>
        </div>
      </article>
    </ServerNoteEnv>
  )
}

type QuestionDraft = { text: string; request_id: string }

function QuestionForm({ task, busy, onBusy, close }: {
  task: Pending; busy: boolean; onBusy: (value: boolean) => void; close: () => void
}) {
  const slot = 'sp-handover-question:' + JSON.stringify([task.id, task.agent_done_by])
  const [pending, setPending] = useState<QuestionDraft>(() => {
    try {
      const saved = JSON.parse(sessionStorage.getItem(slot) ?? 'null')
      if (typeof saved?.text === 'string' && typeof saved.request_id === 'string') return saved
    } catch { /* Empty until this tab can save an attempt. */ }
    return { text: '', request_id: '' }
  })
  const [question, setQuestion] = useState(pending.text)
  const [error, setError] = useState('')
  const sending = useRef(false)
  function discard() {
    sessionStorage.removeItem(slot)
    close()
  }
  async function send(event: FormEvent) {
    event.preventDefault()
    const text = question.trim()
    if (!text || sending.current) return
    sending.current = true
    onBusy(true)
    setError('')
    try {
      const request_id = text === pending.text && pending.request_id ? pending.request_id : Array.from(crypto.getRandomValues(new Uint8Array(16)),
        byte => byte.toString(16).padStart(2, '0')).join('')
      const attempt = { text, request_id }
      sessionStorage.setItem(slot, JSON.stringify(attempt))
      setPending(attempt)
      await postJson('/api/messages', { to: task.agent_done_by, ...attempt })
      discard()
    } catch (e) { setError(e instanceof Error ? e.message : String(e)) }
    finally { sending.current = false; onBusy(false) }
  }
  return <form onSubmit={event => void send(event)}>
    <label>{t('Question for the agent')} <input autoFocus value={question} maxLength={8000} disabled={busy}
      onChange={e => setQuestion(e.target.value)} /></label>
    <button type="submit" className="hv-primary" disabled={busy || !question.trim()}>{t('Send question')}</button>
    <button type="button" disabled={busy} onClick={discard}>{t('Cancel')}</button>
    {error && <p role="alert">{error}</p>}
  </form>
}

export default function Handover({ active }: { active: boolean }) {
  const qc = useQueryClient()
  const queue = useReviewQueue()
  const [selected, setSelected] = useState('')
  const [reading, setReading] = useState(loadReading)
  const [removed, setRemoved] = useState<Set<string>>(new Set())
  const [batch, setBatch] = useState(false)
  const [asking, setAsking] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const scroll = useRef<HTMLDivElement>(null)
  const returnButton = useRef<HTMLButtonElement>(null)
  const commentTarget = useRef<HTMLDivElement>(null)
  const tasks = pending(queue.data?.rows ?? []).filter(task => !removed.has(reviewKey(task)))
  const selectedIndex = Math.max(0, tasks.findIndex(task => task.id === selected))
  const task = tasks[selectedIndex]
  const style = { '--read-size': reading.size + 'px', '--read-width': reading.width } as CSSProperties

  function select(id: string) {
    setSelected(id)
    setAsking(false)
    setError('')
    scroll.current?.scrollTo?.(0, 0)
  }
  function move(step: number) {
    const next = tasks[(selectedIndex + tasks.length + step) % tasks.length]
    if (next) select(next.id)
  }
  function forget(review: ReviewTask) {
    setRemoved(prev => new Set(prev).add(reviewKey(review)))
    void qc.invalidateQueries({ queryKey: ['lens'] })
  }
  async function accept() {
    if (!task || busy) return
    setBusy(true)
    setError('')
    try {
      await acceptReview(task.id, { status: task.status ?? '', report: reportStamp(task) })
      forget(task)
    } catch (e) { setError(String(e instanceof Error ? e.message : e)) }
    finally { setBusy(false) }
  }
  useEffect(() => {
    function key(event: KeyboardEvent) {
      const target = event.target
      if (!active || batch || asking || busy || !task || event.repeat || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey
          || (target instanceof Element && target.closest('input, textarea, select, [contenteditable="true"]'))
          || document.querySelector('[aria-modal="true"]')) return
      switch (event.key.toLowerCase()) {
        case 'j': move(1); break
        case 'k': move(-1); break
        case 'a': void accept(); break
        case 'r': returnButton.current?.click(); break
        case 'q': if (task.agent_done_by) setAsking(true); break
        case 'c': commentTarget.current?.querySelector('button')?.click(); break
        default: return
      }
      event.preventDefault()
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  })

  return (
    <div className="hv" aria-label={t('Handovers')} style={style}>
      <aside className="hv-queue" aria-label={t('Review queue')}>
        <h2>{t('Review queue')} <small>{tasks.length}</small></h2>
        {queue.isError && <p role="alert">{t('Could not load handovers.')}</p>}
        {!queue.isPending && !queue.isError && tasks.length === 0 && <p>{t('No handovers are waiting.')}</p>}
        {tasks.map(row => (
          <button key={row.id} type="button" disabled={busy} aria-current={!batch && row.id === task?.id ? 'page' : undefined}
            onClick={() => { setBatch(false); select(row.id) }}>
            <b>{row.title}</b><small>{row.agent_done_by || row.project} · {formatStamp(row.agent_done_at)}</small>
          </button>
        ))}
        <button type="button" disabled={busy} aria-current={batch ? 'page' : undefined} onClick={() => { select(''); setBatch(true) }}>
          <b>{t('Ready to close?')}</b>
        </button>
      </aside>
      {batch ? <ReadyToClose onBusy={setBusy} /> : <main className="hv-main">
        <div className="hv-scroll" ref={scroll}>{task && <Report key={reviewKey(task) + ':' + task.noteVersion} task={task} reading={reading}
          onReading={value => { setReading(value); persistJsonPref(READING_KEY, value) }}
          commentTarget={commentTarget} />}</div>
        {task && <footer className="hv-verdict">
          {asking ? <QuestionForm key={task.id + ':' + task.agent_done_by} task={task} busy={busy}
            onBusy={setBusy} close={() => setAsking(false)} /> : <>
            <button type="button" onClick={() => move(-1)} aria-label={t('Previous handover')}>← <kbd>K</kbd></button>
            <button type="button" onClick={() => move(1)} aria-label={t('Next handover')}>→ <kbd>J</kbd></button>
            <span className="hv-spacer" />
            <button type="button" disabled={!task.agent_done_by || busy} onClick={() => setAsking(true)}>{t('Ask')} <kbd>Q</kbd></button>
            <SendBack task={task} triggerRef={returnButton} disabled={busy} shortcut="R" className="hv-return" onReturned={(_, returned) => forget(returned)} />
            <button type="button" className="hv-primary" disabled={busy} onClick={() => void accept()}>{t('Accept')} <kbd>A</kbd></button>
          </>}
          {error && <p role="alert">{error}</p>}
        </footer>}
      </main>}
    </div>
  )
}
