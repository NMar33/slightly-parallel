/**
 * The «Agents» tab: every chat Slightly Parallel recorded for
 * the project, as a page in the terminal window. The "+" menu's «Resume…»
 * opens it.
 *
 * A row: the chat's name, tool and agent id; its last activity and turns of
 * the last seven days; the activity index with its reasons in a tooltip
 * (activity.ts); and what a click does — a chat running in a tab goes to
 * that tab, a sleeping tab wakes, any other chat resumes in a new terminal
 * through the window's own resume path (its confirm modal). A row opens to
 * the chat's first and last messages, read when opened.
 *
 * The list comes from GET /api/terminal/project-agents; which chats run now
 * comes from the window's own live terminal list (`liveOf`).
 */

import { replacementLabel } from '../../../agentops/Display'
import { Fragment, useMemo, useState, type MouseEvent } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Check, ChevronDown, ChevronRight, Play, Search, Sun, X } from 'lucide-react'

import { Modal } from '../../../../components/Modal'

import { getJson } from '../../../../lib/getJson'
import { locale, t, tn } from '../../../../i18n/scope/aqua'
import { formatErrorClock } from '../model'
import { Dot } from '../parts'
import { arrange, rowsOf, type AgentRow, type GroupBy, type Live, type ProjectAgent, type Show, type SortBy } from './agentsList'
import type { BatchResult, ResumePreview } from './batch'
import type { ResumeMany } from './useResumeMany'

export type { ResumeMany } from './useResumeMany'

const cell = 'border-b border-border-subtle px-8 py-4 align-top'
const select = 'h-[24px] rounded-input bg-surface px-4 text-12'

function when(at: number | null | string | undefined): string {
  if (at == null || at === '') return t('Unknown')
  const value = new Date(typeof at === 'number' ? at * 1000 : at)
  if (Number.isNaN(value.getTime())) return t('Unknown')
  return new Intl.DateTimeFormat(locale(), { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(value)
}

/** `role` "" and `turn` null: the end of one message longer than the server reads (its start is not known). */
interface Message { turn: number | null; at: string; role: 'user' | 'agent' | ''; text: string }
interface PreviewData { first: Message[]; last: Message[]; more: boolean }

function Preview({ agentId }: { agentId: string }) {
  const q = useQuery({
    queryKey: ['terminal', 'agent-preview', agentId],
    queryFn: ({ signal }) => getJson<PreviewData>(`/api/terminal/project-agents/${encodeURIComponent(agentId)}/preview`, signal),
    staleTime: 30_000, retry: false,
  })
  if (q.isPending) return <p role="status" className="m-0 py-6 aq-ink3">{t('Loading excerpts…')}</p>
  if (!q.data) return <p role="alert" className="m-0 py-6">{t('Could not load excerpts.')}</p>
  const { first, last, more } = q.data
  if (!first.length && !last.length) return <p className="m-0 py-6 aq-ink3">{t('No messages recorded yet.')}</p>
  const line = (m: Message, i: number) => (
    <li key={`${m.turn}:${m.role}:${i}`} className="flex flex-col gap-2 py-4">
      {m.role && <span className="font-mono text-10 aq-ink3">{m.role === 'user' ? t('You') : t('Agent')} · {when(m.at)}</span>}
      <p className="m-0 whitespace-pre-wrap break-words line-clamp-6">{m.text}</p>
    </li>
  )
  return (
    <ol className="m-0 list-none p-0 py-4 text-12 divide-y divide-border-subtle" aria-label={t('First and last messages')}>
      {first.map(line)}
      {more && <li className="py-4 aq-ink3" aria-hidden>…</li>}
      {last.map(line)}
    </ol>
  )
}

/** A row that may be resumed in a batch: resumable, and no tab holds it (running or asleep). */
export const selectable = (r: AgentRow) => r.resumable && !!r.cmd && !r.live

type Confirming = Array<{ row: AgentRow; preview?: ResumePreview; error?: string }>

function ResultLine({ r }: { r: BatchResult }) {
  if (r.state === 'starting') return <span className="text-11 aq-ink3" role="status">{t('starting…')}</span>
  if (r.state === 'started') return <span className="inline-flex items-center gap-4 text-11" style={{ color: 'var(--aq-up)' }}><Check size={11} />{t('started')}</span>
  if (r.state === 'waiting') return <span className="text-11 whitespace-normal" style={{ color: 'var(--aq-wait)' }}>{t('{what} asked for a password; the command may have been lost — resume it again', { what: r.reason })}</span>
  if (r.state === 'skipped') return <span className="text-11 aq-ink3 whitespace-normal">{t('skipped: already running in {tab}', { tab: r.reason })}</span>
  if (r.state === 'cancelled') return <span className="text-11 aq-ink3">{t('not started: cancelled')}</span>
  return <span className="inline-flex items-start gap-4 text-11 whitespace-normal" style={{ color: 'var(--aq-down)' }}><X size={11} className="mt-[2px] shrink-0" />{t('didn’t start: {reason}', { reason: r.reason })}</span>
}

export function AgentsPage({ teamMode, project, now, liveOf, onGo, onWake, onResume, many }: {
  teamMode?: boolean
  project: string
  /** Epoch milliseconds: the index's «today». */
  now: number
  liveOf: (agentId: string) => Live | null
  onGo: (sid: string) => void
  onWake: (sid: string) => void
  onResume: (agentId: string) => void
  /** Resume several at once; left out, the page has no checkboxes. */
  many?: ResumeMany
}) {
  const q = useQuery({
    queryKey: teamMode ? ['terminal', 'project-agents', project, 'teams'] : ['terminal', 'project-agents', project],
    queryFn: ({ signal }) => getJson<{ agents: ProjectAgent[] }>(`/api/terminal/project-agents?project=${encodeURIComponent(project)}`, signal).then((d) => d.agents ?? []),
    staleTime: 15_000, retry: false, enabled: !!project,
  })
  const [sort, setSort] = useState<SortBy>('index')
  const [group, setGroup] = useState<GroupBy>('tool')
  const [show, setShow] = useState<Show>('all')
  const [query, setQuery] = useState('')
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set())
  const rows = useMemo(() => rowsOf(q.data ?? [], liveOf, now / 1000), [q.data, liveOf, now])
  const groups = arrange(rows, { sort, group, show, query })
  const shown = groups.reduce((n, g) => n + g.rows.length, 0)
  const toggle = (id: string) => setOpen((s) => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n })

  /* ------------------------------------------------- resume several at once */
  // The batch itself (ticks, results, running) is the window's: it outlives this tab.
  const [confirming, setConfirming] = useState<Confirming | null>(null)
  const picked = many?.picked ?? new Set<string>()
  const results: Record<string, BatchResult> = many?.results ?? {}
  const busy = !!many?.busy
  const byId = new Map(rows.map((r) => [r.agent_id, r]))
  // A chat that started running since it was ticked cannot be resumed again.
  const chosen = [...picked].filter((id) => { const r = byId.get(id); return !!r && selectable(r) })
  const shownSelectable = groups.flatMap((g) => g.rows).filter(selectable)
  const pick = (id: string, on: boolean) => many?.pick(id, on)
  const ask = async () => {
    const list = chosen.map((id) => byId.get(id)!)
    setConfirming(list.map((row) => ({ row })))
    const got = await Promise.all(list.map((row) => many!.preview(row.agent_id).then(
      (preview) => ({ row, preview }),
      (e: unknown) => ({ row, error: e instanceof Error ? e.message : String(e) }))))
    setConfirming((c) => (c ? got : c))
  }
  const go = (list: Confirming) => {
    const items = list.flatMap(({ row, preview }) => (preview && row.cmd ? [{ agent: row.agent_id, cmd: row.cmd, preview }] : []))
    setConfirming(null)
    if (many && !many.busy) many.start(items)
  }
  const ready = confirming?.filter((x) => x.preview && x.row.cmd) ?? []
  const loading = !!confirming?.some((x) => !x.preview && !x.error)

  return (
    <section className="h-full flex flex-col gap-10 px-16 py-12 min-h-0" aria-label={t('Agents')} data-page="agents"
      style={{ background: 'var(--aq-panel)', color: 'var(--aq-ink)' }}>
      <header className="flex shrink-0 items-baseline gap-8">
        <h2 className="m-0 text-14 font-medium">{t('Agents')}</h2>
        <span className="text-12 aq-ink3">{project}</span>
        {q.data && <span className="ml-auto font-mono text-11 aq-ink3">{tn(rows.length, '{n} chat', '{n} chats')}</span>}
      </header>
      <div className="flex shrink-0 flex-wrap items-end gap-8">
        <label className="grid gap-4 flex-1 min-w-[160px]"><span className="aq-label">{t('Search')}</span>
          <span className="relative flex items-center">
            <Search size={12} className="absolute left-[6px] aq-ink3" />
            <input type="search" autoFocus className={select + ' w-full pl-20'} placeholder={t('Name or agent id')} aria-label={t('Search by name or agent id')}
              value={query} disabled={busy} onChange={(e) => setQuery(e.target.value)} />
          </span>
        </label>
        <label className="grid gap-4"><span className="aq-label">{t('Sort by')}</span>
          <select className={select} value={sort} disabled={busy} onChange={(e) => setSort(e.target.value as SortBy)}>
            <option value="index">{t('Activity index')}</option>
            <option value="last">{t('Last activity')}</option>
            <option value="name">{t('Name')}</option>
          </select>
        </label>
        <label className="grid gap-4"><span className="aq-label">{t('Group by')}</span>
          <select className={select} value={group} disabled={busy} onChange={(e) => setGroup(e.target.value as GroupBy)}>
            <option value="tool">{t('Tool')}</option>
            <option value="none">{t('None')}</option>
          </select>
        </label>
        <label className="grid gap-4"><span className="aq-label">{t('Show')}</span>
          <select className={select} value={show} disabled={busy} onChange={(e) => setShow(e.target.value as Show)}>
            <option value="all">{t('All')}</option>
            <option value="running">{t('Running')}</option>
            <option value="stopped">{t('Not running')}</option>
          </select>
        </label>
      </div>
      {many && (
        <div className="flex shrink-0 flex-wrap items-center gap-8 text-12" data-batch>
          <button type="button" className="aq-btn line disabled:opacity-40" disabled={busy || !shownSelectable.length}
            onClick={() => many.setPicked(new Set([...picked, ...shownSelectable.map((r) => r.agent_id)]))}>{t('Select all shown')}</button>
          <button type="button" className="aq-btn line disabled:opacity-40" disabled={busy || !chosen.length} onClick={() => many.setPicked(new Set())}>{t('Clear')}</button>
          <button type="button" className="aq-btn solid disabled:opacity-40" disabled={busy || !chosen.length} onClick={() => void ask()}>
            <Play size={12} />{t('Resume selected ({n})', { n: chosen.length })}
          </button>
          {busy && <>
            <span className="aq-ink3" role="status">{t('Resuming one or two at a time…')}</span>
            <button type="button" className="aq-btn line" onClick={many.cancel}>{t('Cancel the rest')}</button>
          </>}
        </div>
      )}
      <div className="aq-scroll min-h-0 flex-1 overflow-auto rounded-[6px] border border-border-subtle bg-base">
        {q.isPending && project ? <p role="status" className="m-0 px-10 py-12 aq-ink3">{t('Reading the chats…')}</p>
          : q.isError ? <p role="alert" className="m-0 px-10 py-12">{t('Could not read the chats of this project.')}</p> : (
          <table aria-label={t('Chats of this project')} className="w-full border-separate border-spacing-0 text-12 tabular-nums">
            {groups.map((g) => (
              <tbody key={g.key}>
                {g.title && <tr className="bg-surface"><th scope="rowgroup" colSpan={5} className={cell + ' text-left font-mono font-normal'}>
                  {g.title}<span className="ml-8 aq-ink3">{g.rows.length}</span>
                </th></tr>}
                {g.rows.map((r) => {
                  const name = r.name || r.agent_id
                  const tip = r.act.reasons.join(' · ')
                  return (
                    <Fragment key={r.agent_id}>
                      <tr data-agent={r.agent_id}>
                        <td className={cell}>
                          <div className="flex items-start gap-4">
                            {many && <input type="checkbox" className="mt-[5px] accent-[var(--aq-accent)] disabled:opacity-30" aria-label={t('Select {name}', { name })}
                              title={selectable(r) ? undefined : r.live ? t('Running or asleep in a tab: not resumed again') : t('Its tool or session id was not recorded')}
                              disabled={busy || !selectable(r)} checked={selectable(r) && picked.has(r.agent_id)} onChange={(e) => pick(r.agent_id, e.target.checked)} />}
                            <button type="button" className="aq-btn icon shrink-0" aria-expanded={open.has(r.agent_id)}
                              aria-label={t('First and last messages of {name}', { name })} onClick={() => toggle(r.agent_id)}>
                              {open.has(r.agent_id) ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                            </button>
                            <span className="flex flex-col min-w-0">
                              <span className="font-medium truncate max-w-[280px]" title={name}>{name}</span>
                              {teamMode && r.replacement && <span className="text-11">{replacementLabel(r.replacement)}</span>}
                              <span className="flex items-center gap-6 text-11 aq-ink3">
                                <span>{r.toolName}</span><span className="font-mono">{r.agent_id}</span>
                              </span>
                              {r.live?.error && (
                                <span className="text-11 truncate max-w-[280px]" style={{ color: 'var(--aq-down)' }} title={r.live.error.text}>
                                  {t('stopped on error, {time}', { time: formatErrorClock(r.live.error.at) })}
                                </span>
                              )}
                              {r.live?.permission && (
                                <span className="text-11 truncate max-w-[280px]" style={{ color: 'var(--aq-wait)' }} title={r.live.permission.text}>
                                  {r.live.permission.kind === 'action'
                                    ? t('waiting for action in agy, since {time}', { time: formatErrorClock(r.live.permission.at) })
                                    : t('waiting for permission, since {time}', { time: formatErrorClock(r.live.permission.at) })} · {r.live.permission.text}
                                </span>
                              )}
                            </span>
                          </div>
                        </td>
                        <td className={cell + ' whitespace-nowrap'}>
                          <span className="flex flex-col">
                            <span className="font-mono text-11">{when(r.last_active)}</span>
                            <span className="text-11 aq-ink3">{tn(r.turns_7d, '{n} turn in 7 days', '{n} turns in 7 days')}</span>
                          </span>
                        </td>
                        <td className={cell}>
                          <span className="flex flex-col" title={tip} data-index={r.act.score}>
                            <span className="font-mono text-11">{r.act.score}</span>
                            <span className="text-11 aq-ink3 truncate max-w-[180px]">{r.act.reasons[0]}</span>
                          </span>
                        </td>
                        <td className={cell + ' text-right whitespace-nowrap'}>
                          {results[r.agent_id] && <div className="mb-2 max-w-[260px] ml-auto" data-result={results[r.agent_id]!.state}><ResultLine r={results[r.agent_id]!} /></div>}
                          {r.live && !r.live.asleep ? (
                            <button type="button" className="aq-btn line" data-action="go" onClick={() => onGo(r.live!.sid)}
                              title={t('Go to the tab it runs in')}>
                              <Dot s={{ state: r.live.state ?? 'unknown', asleep: r.live.asleep, starting: r.live.starting, stall: r.live.stall }} />{t('open in tab {name}', { name: r.live.title })}
                            </button>
                          ) : r.live ? (
                            <button type="button" className="aq-btn line" data-action="wake" onClick={() => onWake(r.live!.sid)}
                              title={t('{name} is asleep in tab {tab}', { name, tab: r.live.title })}><Sun size={12} />{t('Wake')}</button>
                          ) : r.resumable ? (
                            <button type="button" className="aq-btn solid disabled:opacity-40" data-action="resume" disabled={busy} onClick={() => onResume(r.agent_id)}
                              title={t('Resume this chat in a new terminal')}><Play size={12} />{t('Resume')}</button>
                          ) : (
                            <span className="text-11 aq-ink3" title={t('Its tool or session id was not recorded')}>{t('cannot be resumed')}</span>
                          )}
                        </td>
                      </tr>
                      {open.has(r.agent_id) && <tr className="bg-surface"><td colSpan={5} className="border-b border-border-subtle px-32"><Preview agentId={r.agent_id} /></td></tr>}
                    </Fragment>
                  )
                })}
              </tbody>
            ))}
            {!shown && <tbody><tr><td colSpan={5} className="px-10 py-12 aq-ink3">{rows.length ? t('No chat matches these filters.') : t('No chats recorded in this project yet.')}</td></tr></tbody>}
          </table>
        )}
      </div>
      {confirming && many && (
        <Modal label={tn(confirming.length, 'Resume {n} chat', 'Resume {n} chats')} onClose={() => setConfirming(null)} isolateKeys width="w-[620px]">
          <h2 className="mt-0 mb-8 text-14">{tn(confirming.length, 'Resume {n} chat', 'Resume {n} chats')}</h2>
          <p className="m-0 mb-8 text-12 aq-ink3">{t('Each opens in its own new tab, one or two at a time; each is checked until its agent runs.')}</p>
          <ol className="m-0 p-0 list-none flex flex-col gap-6 max-h-[50vh] overflow-auto text-12" aria-label={t('Chats to resume')}>
            {confirming.map(({ row, preview, error }) => (
              <li key={row.agent_id} data-confirm={row.agent_id} className="flex flex-col gap-2 border-b border-border-subtle pb-6">
                <span><span className="font-medium">{row.name || row.agent_id}</span><span className="ml-6 aq-ink3">{row.toolName}</span></span>
                {preview ? <>
                  <code className="font-mono text-11 break-all">{preview.command ?? ''}</code>
                  <span className="text-11 aq-ink3 break-all">{t('Terminal folder: {path}', { path: preview.cwd })}</span>
                </> : error ? <span className="text-11" style={{ color: 'var(--aq-down)' }}>{t('cannot be resumed: {reason}', { reason: error })}</span>
                  : <span className="text-11 aq-ink3" role="status">{t('Reading…')}</span>}
              </li>
            ))}
          </ol>
          <div className="mt-14 flex justify-end gap-8">
            <button type="button" autoFocus className="aq-btn" onClick={() => setConfirming(null)}>{t('Cancel')}</button>
            <button type="button" className="aq-btn solid disabled:opacity-40" disabled={busy || loading || !ready.length} onClick={(e) => {
              if ((many.trusted ?? ((ev: MouseEvent) => ev.nativeEvent.isTrusted))(e)) go(confirming)
            }}>{tn(ready.length, 'Resume {n} chat', 'Resume {n} chats')}</button>
          </div>
        </Modal>
      )}
    </section>
  )
}
