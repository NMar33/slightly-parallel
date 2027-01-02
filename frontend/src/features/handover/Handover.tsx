/**
 * Control Center 3 × 3: everything that
 * waits for the operator on one screen. Columns are the three phases a task
 * meets the operator in (To launch · Doing · To accept), rows are how much
 * attention it asks (Critical · May need · Internal). Read from
 * GET /api/control-center; every move is a verdict, a comment or a summary
 * written through the task routes.
 */

import { useEffect, useMemo, useState, type CSSProperties } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronRight, Maximize2, Minimize2, Undo2 } from 'lucide-react'

import { Button } from '../../components/primitives/Button'
import { ProjectPills } from '../../components/ProjectPills'
import { Segmented } from '../../components/Segmented'
import { FIELD } from '../../components/ui'
import { t } from '../../i18n/scope/handover'
import { api, qk } from '../../lib/api'
import { fail } from '../../lib/getJson'
import { ProjectMark } from '../notes/render/parts'
import { SurfaceTaskOpener } from '../notes/render/taskOpener'
import { BatchCard, TaskCard } from './cards'
import {
  ATTENTIONS, cellCards, cellItems, CONTROL_CENTER_KEY, highestAttention, packsWith, postBatch, primaryAction, sliceOf, STAGES, useControlCenter,
  type ControlCenterSnapshot, type HumanAttention, type ReviewStage, type View,
} from './contract'
import { ATTENTION_WORD, DeskProvider, Dot, STAGE_HINT, STAGE_WORD, tabOf, UNDO_WORD, useDeskState, type Desk, type Layer } from './desk'
import { Overlay } from './TaskWindow'
import './handover.css'

const READ_SIZES = ['14', '16', '19'] as const
const MASS: Record<ReviewStage, string> = { to_launch: 'Launch all', doing_blocked: 'Resume all', to_accept: 'Confirm all' }
type Cell = { stage: ReviewStage; attention: HumanAttention }

/** A cell's content: thin project dividers, then the cards. */
function CellBody({ snapshot, view, cell, full, gone }: { snapshot: ControlCenterSnapshot | undefined; view: View; cell: Cell; full: boolean; gone: ReadonlySet<string> }) {
  const groups = cellItems(snapshot, view, cell.stage, cell.attention, gone)
  if (!groups.length) return <p className="m-0 text-11 font-mono text-tertiary px-2 py-4">—</p>
  return (
    <>
      {groups.map((group) => (
        <div key={group.project} className="flex flex-col gap-6 min-w-0" data-project={group.project}>
          <div className="flex items-center gap-6 min-w-0 pr-48">
            <ProjectMark code={group.project} />
            <span className="text-10 font-mono text-tertiary tabular">{group.items.length}</span>
            <span className="flex-1 border-t border-border-subtle" />
          </div>
          {group.items.map((item) => (item.type === 'batch'
            ? <BatchCard key={item.batch.note_id} batch={item.batch} open={item.open} full={full} />
            : <TaskCard key={item.card.task_id} card={item.card} full={full} />))}
        </div>
      ))}
    </>
  )
}

/**
 * The project the screen is narrowed to, '' for all. On the web page it is the address's `?project=`, so a
 * link, a reload and Back keep it; in the terminal window the address belongs to the window, so it is held here.
 */
function useProjectFilter(webPage: boolean): [string, (project: string) => void] {
  const [params, setParams] = useSearchParams()
  const [held, setHeld] = useState('')
  const named = (params.get('project') ?? '').trim()
  const choose = (project: string) => {
    // The project already chosen is not a step of its own for Back.
    if (project === named) return
    setParams((old) => {
      const next = new URLSearchParams(old)
      if (project) next.set('project', project)
      else next.delete('project')
      return next
    })
  }
  return webPage ? [named, choose] : [held, setHeld]
}

/** All projects, then each one. The chosen project stays in the strip even when the list does not name it. */
function ProjectStrip({ project, onProject }: { project: string; onProject: (project: string) => void }) {
  const listed = useQuery({ queryKey: qk.snapshot(), queryFn: ({ signal }) => api.snapshot(signal) })
  const codes = (listed.data?.projects ?? []).map((p) => p.code)
  if (project && !codes.includes(project)) codes.unshift(project)
  return <ProjectPills label={false} dots projects={codes} value={project} onPick={onProject} all={{ text: t('All projects') }} />
}

export default function Handover({ active = true, webPage = false }: { active?: boolean; webPage?: boolean }) {
  const qc = useQueryClient()
  const [project, setProject] = useProjectFilter(webPage)
  const got = useControlCenter(project)
  const snapshot = got.data
  const state = useDeskState()
  const [view, setView] = useState<View>('my')
  const [density, setDensity] = useState<'compact' | 'detailed'>('compact')
  const [focus, setFocus] = useState<Cell | null>(null)
  const [internalOpen, setInternalOpen] = useState(false)
  const [stack, setStack] = useState<Layer[]>([])
  const [ticked, setTicked] = useState<ReadonlySet<string>>(new Set())
  const [summaryTitle, setSummaryTitle] = useState('')
  const [readSize, setReadSize] = useState<(typeof READ_SIZES)[number]>('14')
  const { gone, undo, undoDepth, decideMany, remember, busy } = state
  // Cards ticked for a summary belong to the list they were ticked in.
  const [tickedIn, setTickedIn] = useState(project)
  if (tickedIn !== project) { setTickedIn(project); setTicked(new Set()) }

  const groupsOf = (v: View, cell: Cell) => cellItems(snapshot, v, cell.stage, cell.attention, gone)
  const count = (v: View, cell: Cell) => groupsOf(v, cell).reduce((n, g) => n + g.items.length, 0)
  const total = (v: View) => STAGES.reduce((n, stage) => n + ATTENTIONS.reduce((m, attention) => m + count(v, { stage, attention }), 0), 0)

  const desk = useMemo<Desk>(() => ({
    ...state, view, detailed: density === 'detailed', ticked,
    openTask: (id, asked = 'review') => {
      // The window's arrows walk the tasks of the cell the task waits in.
      const card = snapshot?.cards.find((c) => c.task_id === id) ?? snapshot?.batches.flatMap((b) => b.sections).find((s) => s.task_id === id)?.card
      const siblings = card ? cellCards(cellItems(snapshot, view, card.stage, card.effective_human_attention, gone)).map((c) => c.task_id) : []
      // A chip in a text does not say whether the task waits: the desk's own card answers, else the window finds out.
      setStack([{ kind: 'task', id, ...tabOf(asked, Boolean(card)), siblings: siblings.includes(id) ? siblings : [id] }])
    },
    openNote: (id) => setStack([{ kind: 'note', id }]),
    toggleTick: (id) => setTicked((old) => { const next = new Set(old); if (!next.delete(id)) next.add(id); return next }),
    canTick: (card) => ticked.has(card.task_id) || packsWith(card, snapshot?.cards.find((c) => ticked.has(c.task_id))),
  }), [state, view, density, ticked, snapshot, gone])

  useEffect(() => {
    if (!active) return
    function onKey(event: KeyboardEvent) {
      const typing = event.target instanceof Element && event.target.closest('input, textarea, select, [contenteditable="true"]')
      if (typing || document.querySelector('[aria-modal="true"]')) return
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z') { event.preventDefault(); if (!busy) void undo() }
      else if (event.key === 'Escape' && focus) setFocus(null)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [active, focus, undo, busy])

  const massCell = (cell: Cell) => void decideMany(cellCards(groupsOf(view, cell)), primaryAction(cell.stage))

  /** Coordinator: the ticked cards become one summary note on My desk. */
  async function pack() {
    const all = (snapshot?.cards ?? []).filter((c) => ticked.has(c.task_id))
    const first = all[0]
    const cards = all.filter((c) => packsWith(c, first))
    if (!first) return
    try {
      const made = await postBatch({
        project: first.project, stage: first.stage, human_attention: highestAttention(cards),
        title: summaryTitle.trim() || t('Summary: {n} tasks', { n: cards.length }), task_ids: cards.map((c) => c.task_id),
        sections: cards.map((c) => ({ task_id: c.task_id, slice_md: sliceOf(c) })),
      })
      remember(t('A new summary {note} is on My desk', { note: made.note_id ?? '' }), made.op_id)
      setTicked(new Set()); setSummaryTitle(''); setView('my')
    } catch (e) { fail(e) } finally { void qc.invalidateQueries({ queryKey: CONTROL_CENTER_KEY }) }
  }

  function cellTools(cell: Cell, n: number) {
    return (
      <div className="cc3-cell-tools">
        {n > 0 && cell.attention !== 'critical' && <Button variant="text" size="bare" disabled={busy} onClick={() => massCell(cell)}>{MASS[cell.stage]} →</Button>}
        <button type="button" className="cc3-icon" aria-label={t('Focus on this cell')} title={t('Focus on this cell')} onClick={() => setFocus(cell)}>
          <Maximize2 size={12} aria-hidden />
        </button>
      </div>
    )
  }

  function onDropAttention(event: React.DragEvent, attention: HumanAttention) {
    const taskId = event.dataTransfer.getData('text/cc3-task')
    const card = snapshot?.cards.find((c) => c.task_id === taskId)
    if (!card || card.effective_human_attention === attention) return
    event.preventDefault()
    void state.decide(card, 'set_attention', { human_attention: attention })
  }

  const rowCount = (attention: HumanAttention) => STAGES.reduce((n, stage) => n + count(view, { stage, attention }), 0)
  const matrix = (
    <div className="cc3-matrix" role="grid" aria-label={t('Control Center')}>
      <div className="cc3-corner" />
      {STAGES.map((stage) => (
        <div key={stage} className="cc3-colhead" role="columnheader" title={STAGE_HINT[stage]()}>
          <Dot tone={stage} />
          <span className="text-12 font-semibold text-primary">{STAGE_WORD[stage]}</span>
          <span className="text-11 font-mono text-tertiary tabular">{ATTENTIONS.reduce((n, attention) => n + count(view, { stage, attention }), 0)}</span>
        </div>
      ))}
      {ATTENTIONS.map((attention) => {
        const folded = attention === 'internal' && !internalOpen
        const label = `${ATTENTION_WORD[attention]} · ${rowCount(attention)}`
        return [
          attention === 'internal' ? (
            <button key={attention} type="button" className="cc3-spine" aria-expanded={internalOpen} title={internalOpen ? t('Fold Internal') : t('Unfold Internal')}
              onClick={() => setInternalOpen(!internalOpen)}>
              <span className="cc3-spine-text">{folded ? <ChevronRight size={11} aria-hidden /> : <><Dot tone={attention} />{label}</>}</span>
            </button>
          ) : (
            <div key={attention} className="cc3-spine" role="rowheader"><span className="cc3-spine-text"><Dot tone={attention} />{label}</span></div>
          ),
          ...STAGES.map((stage) => {
            const cell = { stage, attention }
            const n = count(view, cell)
            if (folded) {
              return (
                <div key={stage} className="cc3-cell cc3-folded" data-cell={`${stage}:${attention}`}>
                  <button type="button" className="flex items-center gap-6 min-w-0 flex-1 text-left" onClick={() => setInternalOpen(true)}>
                    <span className="text-10 font-mono uppercase tracking-wide text-tertiary">Internal · {n}</span>
                    <span className="text-11 font-mono text-tertiary truncate">{groupsOf(view, cell).map((g) => `${g.project} ${g.items.length}`).join(' · ')}</span>
                  </button>
                  {n > 0 && <Button variant="text" size="bare" disabled={busy} onClick={() => massCell(cell)}>{MASS[stage]} ({n})</Button>}
                </div>
              )
            }
            return (
              <div key={stage} className="cc3-cell" role="gridcell" data-cell={`${stage}:${attention}`}
                onDragOver={(e) => { if (e.dataTransfer.types.includes('text/cc3-task')) e.preventDefault() }} onDrop={(e) => onDropAttention(e, attention)}>
                {cellTools(cell, n)}
                <CellBody snapshot={snapshot} view={view} cell={cell} full={density === 'detailed'} gone={gone} />
              </div>
            )
          }),
        ]
      })}
    </div>
  )

  const focused = focus && (
    <div className="flex flex-col gap-10 min-w-0" data-focus={`${focus.stage}:${focus.attention}`}>
      <div className="cc3-nav">
        <div className="cc3-nav-grid" role="group" aria-label={t('The nine cells')}>
          {ATTENTIONS.map((attention) => STAGES.map((stage) => {
            const on = stage === focus.stage && attention === focus.attention
            return (
              <button key={`${stage}:${attention}`} type="button" aria-pressed={on} className={`cc3-nav-cell ${on ? 'is-on' : ''}`}
                title={`${STAGE_WORD[stage]} × ${ATTENTION_WORD[attention]}`} onClick={() => setFocus({ stage, attention })}>
                <Dot tone={stage} />
                <span className="truncate">{STAGE_WORD[stage]} · {ATTENTION_WORD[attention]}</span>
                <span className="ml-auto tabular">{count(view, { stage, attention })}</span>
              </button>
            )
          }))}
        </div>
        <div className="flex flex-col items-end gap-6">
          <Button variant="secondary" size="sm" iconLeft={<Minimize2 size={12} />} onClick={() => setFocus(null)}>{t('The whole grid')}</Button>
          <Segmented label={t('Text size')} shape="pill" value={readSize} onChange={setReadSize} options={READ_SIZES.map((s) => [s, `${s} px`] as const)} />
          {count(view, focus) > 0 && <Button variant="text" size="bare" disabled={busy} onClick={() => massCell(focus)}>{MASS[focus.stage]} →</Button>}
        </div>
      </div>
      <div className="cc3-read flex flex-col gap-8 min-w-0" style={{ '--cc3-read': `${readSize}px` } as CSSProperties}>
        <CellBody snapshot={snapshot} view={view} cell={focus} full gone={gone} />
      </div>
    </div>
  )

  return (
    <DeskProvider value={desk}>
      <SurfaceTaskOpener value={(id) => desk.openTask(id, 'auto')}>
        <div className={`cc3 ${webPage ? 'cc3-web' : 'cc3-aqua'}`} data-density={density} aria-label={t('Handovers')}>
          <header className="cc3-head">
            <h1 className="m-0">{t('Control Center')}</h1>
            <Segmented label={t('Whose desk')} value={view} onChange={setView}
              options={[['my', `My desk · ${total('my')}`, t('Summaries and what waits for you directly')], ['coordinator', `Coordinator · ${total('coordinator')}`, t('Every open request, before it is packed into a summary')]]} />
            <Segmented label={t('Density')} value={density} onChange={setDensity} tone="hover" options={[['compact', 'Compact'], ['detailed', 'Detailed']]} />
            {view === 'coordinator' && ticked.size > 0 && (
              <form className="flex items-center gap-6" onSubmit={(e) => { e.preventDefault(); void pack() }}>
                <input className={`${FIELD} w-[240px] font-sans`} value={summaryTitle} maxLength={160} aria-label={t('The summary\'s title')} placeholder={t('The summary\'s title')}
                  onChange={(e) => setSummaryTitle(e.target.value)} />
                <Button type="submit" variant="primary" size="sm" disabled={busy}>{t('Pack into a summary ({n}) → My desk', { n: ticked.size })}</Button>
              </form>
            )}
            <span className="ml-auto flex items-center gap-6">
              <Button variant="ghost" size="sm" disabled={undoDepth === 0 || busy} title="Ctrl+Z" iconLeft={<Undo2 size={12} />} onClick={() => void undo()}>
                {UNDO_WORD}{undoDepth > 0 && <span className="text-tertiary tabular">{undoDepth}</span>}
              </Button>
            </span>
            <ProjectStrip project={project} onProject={setProject} />
          </header>
          {got.isError && <p role="alert" className="m-0 text-13 text-status-red">{t('Could not load handovers.')}</p>}
          {snapshot && total('my') === 0 && total('coordinator') === 0 && <p className="m-0 text-13 text-tertiary" data-empty>{t('No handovers are waiting.')}</p>}
          <div className="min-w-0">{focused || matrix}</div>
          {stack.length > 0 && (
            <Overlay stack={stack} onStack={setStack}
              cardOf={(id) => snapshot?.cards.find((c) => c.task_id === id) ?? snapshot?.batches.flatMap((b) => b.sections).find((s) => s.task_id === id)?.card ?? undefined}
              batchOf={(id) => snapshot?.batches.find((b) => b.note_id === id)} />
          )}
        </div>
      </SurfaceTaskOpener>
    </DeskProvider>
  )
}

export function HandoverPage() {
  useEffect(() => { document.title = `${t('Control Center')} — Slightly Parallel` }, [])
  return <Handover active webPage />
}
