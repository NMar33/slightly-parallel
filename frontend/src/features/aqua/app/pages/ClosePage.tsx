/**
 * The «Close unneeded» tab (tk_62ac0568): the window's terminals, the most
 * unneeded first (closeList.ts has the order), to close or put to sleep
 * several at once. The "+" menu's «Close unneeded…» opens it.
 *
 * Same pattern as the Agents page's multi-select: checkboxes, «Select all
 * shown» (the empty and the ended ones only), «Clear», one confirm listing
 * the chosen terminals, then one at a time — re-checked first, the result
 * read back and shown on the row (closed, asleep, skipped, failed).
 *
 * Reuses the terminal limit panel's data (GET /api/terminal/limit: last
 * opened, last action, memory, under the same query key) and its labels.
 */

import { useEffect, useMemo, useRef, useState, type MouseEvent } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, Check, Moon, Search, X } from 'lucide-react'

import { Modal } from '../../../../components/Modal'
import { getJson } from '../../../../lib/getJson'
import { t, tn } from '../../../../i18n/scope/aqua'
import type { TerminalLimitSession, TerminalLimitSnapshot } from '../../../../lib/terminalLimit'
import { memoryText, whenText } from '../limitLabels'
import type { AquaSession } from '../model'
import { SHOWN_WORD } from '../parts'
import {
  arrangeClose, classify, defaultPick, inputOf, wantsInput,
  type Candidate, type CloseResult, type Input, type InputLine,
} from './closeList'
import type { CloseAction, CloseMany } from './useCloseMany'

const cell = 'border-b border-border-subtle px-8 py-4 align-top'
const select = 'h-[24px] rounded-input bg-surface px-4 text-12'

/** What the page needs from the window. */
export interface CloseWorld {
  /** The run's state, held by the window (useCloseMany): it goes on while the tab is closed. */
  many: CloseMany
  /** A fresh read of the terminal list, for the re-check before each one. */
  sessions: () => Promise<AquaSession[]>
  /** The cursor's line and whether the shell runs nothing (GET …/input-line); null when it cannot be read. */
  inputLine: (id: string) => Promise<InputLine | null>
  /** The terminals the restore offer still holds: an ended one there is not ticked by default. */
  restoring?: ReadonlySet<string>
  /** The confirm counts only a real click; tests pass their own. */
  trusted?: (e: MouseEvent) => boolean
}

function ResultLine({ r }: { r: CloseResult }) {
  if (r.state === 'working') return <span className="text-11 aq-ink3" role="status">{t('working…')}</span>
  if (r.state === 'closed') return <span className="inline-flex items-center gap-4 text-11" style={{ color: 'var(--aq-up)' }}><Check size={11} />{r.reason ? t('closed: {reason}', { reason: r.reason }) : t('closed')}</span>
  if (r.state === 'asleep') return <span className="inline-flex items-center gap-4 text-11" style={{ color: 'var(--aq-up)' }}><Moon size={11} />{t('asleep')}</span>
  if (r.state === 'skipped') return <span className="text-11" style={{ color: 'var(--aq-wait)' }}>{t('skipped: {reason}', { reason: r.reason })}</span>
  return <span className="inline-flex items-start gap-4 text-11 whitespace-normal" style={{ color: 'var(--aq-down)' }}><X size={11} className="mt-[2px] shrink-0" />{t('failed: {reason}', { reason: r.reason })}</span>
}

const WARN = () => t('In use: closing stops what runs in it')
const NONE: ReadonlySet<string> = new Set()
export const READS_AT_ONCE = 4

/** `run` over `items`, at most `n` at a time; the results in the items' order. */
export async function pool<T, R>(items: T[], n: number, run: (x: T) => Promise<R>): Promise<R[]> {
  const out: R[] = new Array(items.length)
  let next = 0
  const worker = async () => { for (let i = next++; i < items.length; i = next++) out[i] = await run(items[i]!) }
  await Promise.all(Array.from({ length: Math.min(n, items.length) }, worker))
  return out
}

export function ClosePage({ sessions, titleOf, wsOf, ws, canSleep, world }: {
  sessions: AquaSession[]
  titleOf: (s: AquaSession) => string
  wsOf: (s: AquaSession) => { id: string; name: string }
  /** The workspace in front: «this workspace». */
  ws: string
  canSleep: boolean
  world: CloseWorld
}) {
  const { many } = world
  const { busy, picked, pick, setPicked, results } = many
  const limit = useQuery({
    queryKey: ['terminal', 'limit'],
    queryFn: ({ signal }) => getJson<TerminalLimitSnapshot>('/api/terminal/limit', signal),
    refetchInterval: busy ? false : 10_000, gcTime: 0, retry: false,
  })
  const seenById = useMemo(() => new Map((limit.data?.sessions ?? []).map((x) => [x.id, x])), [limit.data])
  const readable = sessions.filter(wantsInput).map((s) => s.id).sort()
  const inputs = useQuery({
    queryKey: ['terminal', 'close-inputs', readable.join(',')],
    // At most READS_AT_ONCE at a time: each is a tmux read and a process-tree look.
    queryFn: async () => Object.fromEntries(await pool(readable, READS_AT_ONCE, async (id) =>
      [id, await world.inputLine(id).catch(() => null)] as const)) as Record<string, InputLine | null>,
    enabled: readable.length > 0, refetchInterval: busy ? false : 10_000, retry: false,
  })
  const settled = !readable.length || !inputs.isPending

  /** Ranked with its input line when read: its `idle_shell` is the fresher one; else the listing's. */
  const rank = (s: AquaSession, line: InputLine | null | undefined, seen: TerminalLimitSession | undefined): Candidate => {
    const w = wsOf(s)
    const input: Input = inputOf(line)
    const idle = line?.readable ? line.idle_shell === true : s.idle_shell === true
    return classify({ s, title: titleOf(s), ws: w.id, wsName: w.name, seen, input, idle }, Date.now() / 1000)
  }
  const rows = sessions.map((s) => rank(s, inputs.data?.[s.id], seenById.get(s.id)))
  const restoring = world.restoring ?? NONE
  const [scope, setScope] = useState<'here' | 'all'>('here')
  const [query, setQuery] = useState('')
  const shown = arrangeClose(rows, { scope, ws, query })
  const byId = new Map(rows.map((c) => [c.id, c]))

  /* ----------------------------------------------------------- selection */
  const { seeded } = many
  const shownRef = useRef(shown)
  shownRef.current = shown
  const restoringRef = useRef(restoring)
  restoringRef.current = restoring
  useEffect(() => {
    if (seeded.current || busy || !settled || !sessions.length) return
    seeded.current = true
    // The default: the empty and the ended ones shown; never one in use.
    setPicked(new Set(defaultPick(shownRef.current, restoringRef.current)))
  }, [settled, sessions.length, busy, seeded, setPicked])
  const chosen = [...picked].map((id) => byId.get(id)).filter((c): c is Candidate => !!c)
  const sleepers = chosen.filter((c) => c.sleepable)

  /* ------------------------------------------------------------ acting */
  const [confirming, setConfirming] = useState<{ action: CloseAction; list: Candidate[] } | null>(null)
  const recheck = async (id: string): Promise<Candidate | null> => {
    const s = (await world.sessions()).find((x) => x.id === id)
    if (!s) return null
    // The input line and idle_shell read afresh, right before this one is acted on.
    const line = wantsInput(s) ? await world.inputLine(id).catch(() => null) : null
    return rank(s, line, seenById.get(id))
  }
  const go = (action: CloseAction, list: Candidate[]) => {
    setConfirming(null)
    many.start(action, list, recheck)
  }
  const heading = !confirming ? '' : confirming.action === 'close'
    ? tn(confirming.list.length, 'Close {n} terminal', 'Close {n} terminals')
    : tn(confirming.list.length, 'Put {n} chat to sleep', 'Put {n} chats to sleep')
  // Rows gone from the list after a close keep their result, at the end.
  const done = Object.values(results).filter(({ c }) => !byId.has(c.id))

  const row = (c: Candidate, gone = false) => {
    const res = results[c.id]?.r
    return (
      <tr key={c.id} data-close={c.id} data-tier={c.tier} className={gone ? 'opacity-60' : picked.has(c.id) ? 'bg-[var(--aq-hover)]' : ''}>
        <td className={cell}>
          {!gone && <input type="checkbox" className="mt-[3px] accent-[var(--aq-accent)]" aria-label={t('Select {name}', { name: c.title })}
            disabled={busy} checked={picked.has(c.id)} onChange={(e) => pick(c.id, e.target.checked)} />}
        </td>
        <td className={cell}>
          <span className="flex flex-col min-w-0">
            <span className="flex items-center gap-4 font-medium truncate max-w-[260px]" title={c.title}>
              {c.warn && <span className="shrink-0 inline-flex" role="img" data-warn aria-label={WARN()} title={WARN()} style={{ color: 'var(--aq-wait)' }}><AlertTriangle size={12} /></span>}
              <span className="truncate">{c.title}</span>
            </span>
            <span className="text-11 aq-ink3 truncate max-w-[260px]">{c.project || t('No project')}{c.wsName && c.wsName !== c.project ? ` · ${c.wsName}` : ''}</span>
          </span>
        </td>
        <td className={cell}>{c.what}</td>
        <td className={cell}><span data-reason style={c.warn ? { color: 'var(--aq-wait)' } : undefined}>{c.reason}</span></td>
        <td className={cell + ' whitespace-nowrap font-mono text-11 aq-ink2'}>{whenText(c.lastAction)}</td>
        <td className={cell + ' whitespace-nowrap text-11'}>{SHOWN_WORD[c.shown]}</td>
        <td className={cell + ' whitespace-nowrap font-mono text-11'}>{c.memory != null ? memoryText(c.memory) : ''}</td>
        <td className={cell + ' max-w-[240px]'}>{res && <span data-result={res.state}><ResultLine r={res} /></span>}</td>
      </tr>
    )
  }

  return (
    <section className="h-full flex flex-col gap-10 px-16 py-12 min-h-0" aria-label={t('Close unneeded')} data-page="close"
      style={{ background: 'var(--aq-panel)', color: 'var(--aq-ink)' }}>
      <header className="flex shrink-0 items-baseline gap-8">
        <h2 className="m-0 text-14 font-medium">{t('Close unneeded')}</h2>
        <span className="text-12 aq-ink3">{t('The most unneeded first: empty shells, ended, not opened for days, asleep; the ones in use last.')}</span>
        <span className="ml-auto font-mono text-11 aq-ink3">{tn(shown.length, '{n} terminal', '{n} terminals')}</span>
      </header>
      <div className="flex shrink-0 flex-wrap items-end gap-8">
        <label className="grid gap-4 flex-1 min-w-[160px]"><span className="aq-label">{t('Search')}</span>
          <span className="relative flex items-center">
            <Search size={12} className="absolute left-[6px] aq-ink3" />
            <input type="search" autoFocus className={select + ' w-full pl-20'} aria-label={t('Search the terminals')} placeholder={t('Name, project or reason')}
              value={query} disabled={busy} onChange={(e) => setQuery(e.target.value)} />
          </span>
        </label>
        <label className="grid gap-4"><span className="aq-label">{t('Show')}</span>
          <select className={select} value={scope} disabled={busy} onChange={(e) => setScope(e.target.value as 'here' | 'all')}>
            <option value="here">{t('This workspace')}</option>
            <option value="all">{t('All workspaces')}</option>
          </select>
        </label>
      </div>
      <div className="flex shrink-0 flex-wrap items-center gap-8 text-12" data-batch>
        <button type="button" className="aq-btn line disabled:opacity-40" disabled={busy || !defaultPick(shown, restoring).length}
          title={t('The empty and the ended ones shown; the others are ticked one by one')}
          onClick={() => setPicked(new Set([...picked, ...defaultPick(shown, restoring)]))}>{t('Select all shown')}</button>
        <button type="button" className="aq-btn line disabled:opacity-40" disabled={busy || !chosen.length} onClick={() => setPicked(new Set())}>{t('Clear')}</button>
        <button type="button" className="aq-btn solid disabled:opacity-40" disabled={busy || !chosen.length} onClick={() => setConfirming({ action: 'close', list: chosen })}>
          <X size={12} />{t('Close selected ({n})', { n: chosen.length })}
        </button>
        {canSleep && <button type="button" className="aq-btn line disabled:opacity-40" disabled={busy || !sleepers.length}
          title={t('Agent tabs only: the agent stops, the chat stays; the Agents page wakes it')}
          onClick={() => setConfirming({ action: 'sleep', list: sleepers })}>
          <Moon size={12} />{t('Put to sleep selected ({n})', { n: sleepers.length })}
        </button>}
        {busy && <span className="aq-ink3" role="status">{t('One at a time, each checked again first…')}</span>}
      </div>
      <div className="aq-scroll min-h-0 flex-1 overflow-auto rounded-[6px] border border-border-subtle bg-base">
        <table aria-label={t('Terminals of this window')} className="w-full border-separate border-spacing-0 text-12 tabular-nums">
          <thead className="sticky top-0 z-[1] bg-surface">
            <tr>
              <th scope="col" className={cell} />
              {[t('Name'), t('What it is'), t('Why here'), t('Last action'), t('State'), t('Memory'), t('Result')].map((h) => (
                <th key={h} scope="col" className={cell + ' text-left font-normal aq-ink3'}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {shown.map((c) => row(c))}
            {!shown.length && <tr><td colSpan={8} className="px-10 py-12 aq-ink3">{sessions.length ? t('No terminal matches these filters.') : t('No terminal is open.')}</td></tr>}
          </tbody>
          {done.length > 0 && <tbody aria-label={t('Done')}>
            <tr className="bg-surface"><th scope="rowgroup" colSpan={8} className={cell + ' text-left font-mono font-normal'}>{t('Done')}<span className="ml-8 aq-ink3">{done.length}</span></th></tr>
            {done.map(({ c }) => row(c, true))}
          </tbody>}
        </table>
      </div>
      {confirming && (
        <Modal label={heading} onClose={() => setConfirming(null)} isolateKeys width="w-[620px]">
          <h2 className="mt-0 mb-8 text-14">{heading}</h2>
          <p className="m-0 mb-8 text-12 aq-ink3">{confirming.action === 'close'
            ? t('Closing stops the terminal and what runs in it. Each is checked again first: one that changed since now is skipped.')
            : t('The agent stops, the chat stays: the Agents page resumes it. Each is checked again first: one that changed since now is skipped.')}</p>
          {confirming.action === 'close' && confirming.list.some((c) => c.tier === 'ended' && restoring.has(c.id)) && (
            <p className="m-0 mb-8 text-12" data-restore-note style={{ color: 'var(--aq-wait)' }}>
              {t('Closing an ended terminal removes it from the restore offer («Restore all»): it cannot be restored afterwards.')}
            </p>
          )}
          <ol className="m-0 p-0 list-none flex flex-col gap-6 max-h-[50vh] overflow-auto text-12" aria-label={t('Terminals to act on')}>
            {confirming.list.map((c) => (
              <li key={c.id} data-confirm={c.id} className="flex flex-col gap-2 border-b border-border-subtle pb-6">
                <span><span className="font-medium">{c.title}</span><span className="ml-6 aq-ink3">{c.project}</span></span>
                <span className="text-11 aq-ink3">{c.what} · {c.reason}</span>
                {c.warn && <span className="inline-flex items-center gap-4 text-11" data-warn style={{ color: 'var(--aq-wait)' }}><AlertTriangle size={11} />{WARN()}</span>}
              </li>
            ))}
          </ol>
          <div className="mt-14 flex justify-end gap-8">
            <button type="button" autoFocus className="aq-btn" onClick={() => setConfirming(null)}>{t('Cancel')}</button>
            <button type="button" className="aq-btn solid" onClick={(e) => {
              if ((world.trusted ?? ((ev: MouseEvent) => ev.nativeEvent.isTrusted))(e)) go(confirming.action, confirming.list)
            }}>{heading}</button>
          </div>
        </Modal>
      )}
    </section>
  )
}
