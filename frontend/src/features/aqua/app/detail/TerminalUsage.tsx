/**
 * «Who is eating»: the window's live tabs by what they cost, in the
 * resources panel. A row per tab — its state mark and name as the sidebar
 * draws them (a click brings the tab to the front), its project's lane,
 * memory now, CPU from the monitor's last scan — and «put to sleep» through
 * the window's own sleep; then Slightly Parallel's own server. Heaviest
 * memory first; every heading sorts, as the limit panel's table does
 * (sortTable). Sleep asks first only for a tab at work, and says so when it
 * is the tab in front.
 */

import { useId, useMemo, useState } from 'react'
import { Moon } from 'lucide-react'

import { Modal } from '../../../../components/Modal'
import { locale, t } from '../../../../i18n/scope/aqua'
import { useAquaActions, useSessions } from '../api'
import { memoryText } from '../limitLabels'
import { laneOf, shownOf, type AquaSession } from '../model'
import { Dot, Swatch } from '../parts'
import { SortHeading, TABLE_CELL } from '../sortTable'
import { FIRST_SORT, nextSort, sortUsage, useTerminalUsage, type Usage, type UsageRow, type UsageSort } from './usage'

const cell = TABLE_CELL
const number = cell + ' text-right font-mono text-11'

const cpuText = (pct: number | null | undefined) =>
  pct == null ? '—' : `${new Intl.NumberFormat(locale(), { maximumFractionDigits: 1 }).format(pct)}%`

/** The CPU heading's tooltip: what the number is and how old, from the server's own two times. */
function cpuAge(usage: Usage): string {
  if (usage.cpu_measured_at == null) return t('No CPU: the system monitor is off or has not scanned the processes yet.')
  const ago = Math.max(0, Math.round(usage.measured_at - usage.cpu_measured_at))
  return t('Share of the whole machine, from the system monitor’s scan {n} s before the memory was read.', { n: ago })
}

export function TerminalUsage({ front, openTab }: {
  /** The tab in front of this window. */
  front: string
  /** A tab's name clicked: that tab comes to the front (the panel closes). */
  openTab: (id: string) => void
}) {
  const usage = useTerminalUsage()
  const { sessions } = useSessions()
  const act = useAquaActions()
  const [sort, setSort] = useState<UsageSort>(FIRST_SORT)
  const [asking, setAsking] = useState<UsageRow | null>(null)
  const headingId = useId()
  const byId = useMemo(() => new Map(sessions.map((s) => [s.id, s])), [sessions])
  const data = usage.data
  const rows = useMemo(() => sortUsage(data?.sessions ?? [], sort), [data, sort])
  if (!data) return null

  const working = (row: UsageRow, s: AquaSession | undefined) => (s ? shownOf(s) : row.state) === 'working'
  const sleep = (row: UsageRow) => {
    const s = byId.get(row.id)
    if (working(row, s)) setAsking(row)
    else void act.sleep(row.id)
  }
  const heading = (by: UsageSort['by'], name: string, align: 'left' | 'right', title?: string) => (
    <SortHeading name={name} align={align} title={title} onSort={() => setSort(nextSort(sort, by))}
      order={sort.by === by ? sort.descending ? 'descending' : 'ascending' : undefined} />
  )
  return (
    <section className="flex min-w-0 flex-col gap-8" aria-labelledby={headingId}>
      <h2 id={headingId} className="m-0 text-13 font-medium">{t('Terminals by what they use')}</h2>
      <div className="aq-scroll overflow-auto rounded-[6px] border border-border-subtle bg-base">
        <table aria-labelledby={headingId} className="w-full border-separate border-spacing-0 text-12 tabular-nums">
          <thead className="bg-surface">
            <tr>
              {heading('label', t('Name'), 'left')}
              {heading('project', t('Project'), 'left')}
              {heading('memory', t('Memory'), 'right')}
              {heading('cpu', t('CPU'), 'right', cpuAge(data))}
              <th scope="col" className={cell}><span className="sr-only">{t('Sleep')}</span></th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const s = byId.get(row.id)
              return (
                <tr key={row.id} data-usage-row={row.id}>
                  <td className={cell + ' max-w-0 w-1/2'}>
                    <button type="button" className="aq-row h-[24px] min-w-0 max-w-full px-6" aria-current={row.id === front || undefined}
                      title={t('Bring {name} to the front', { name: row.label })} onClick={() => openTab(row.id)}>
                      {s && <Dot s={s} />}<span className="truncate">{row.label}</span>
                    </button>
                  </td>
                  <td className={cell}>
                    {row.project ? <span className="inline-flex items-center gap-6"><Swatch w={{ color: laneOf(row.project) }} />{row.project}</span> : <span className="aq-ink3">{t('No project')}</span>}
                  </td>
                  <td className={number}>{memoryText(row.memory_bytes)}</td>
                  <td className={number}>{cpuText(row.cpu_pct)}</td>
                  <td className={cell + ' w-[1%]'}>
                    <button type="button" className="aq-btn icon" aria-label={t('Put {name} to sleep', { name: row.label })}
                      title={t('Sleep: the agent stops, the chat stays')} onClick={() => sleep(row)}><Moon size={11} /></button>
                  </td>
                </tr>
              )
            })}
            {!rows.length && <tr><td colSpan={5} className={cell + ' aq-ink3'}>{t('No live terminals.')}</td></tr>}
          </tbody>
          {data.server && (
            <tbody>
              <tr data-usage-server>
                <td colSpan={2} className={cell + ' aq-ink2'}>{t('Slightly Parallel’s own server')}</td>
                <td className={number}>{memoryText(data.server.self_rss)}</td>
                <td className={number}>{cpuText(data.server.self_cpu)}</td>
                <td className={cell} />
              </tr>
            </tbody>
          )}
        </table>
      </div>
      {asking && (
        <Modal label={t('Put {name} to sleep', { name: asking.label })} onClose={() => setAsking(null)} isolateKeys>
          <h2 className="mt-0 mb-8 text-14">{t('Put {name} to sleep', { name: asking.label })}</h2>
          <p className="m-0 mb-8 text-12">{t('It is working now: sleep stops the agent in the middle of it. The chat stays; the Agents page resumes it.')}</p>
          {asking.id === front && (
            <p className="m-0 mb-8 text-12" data-front-warning style={{ color: 'var(--aq-wait)' }}>
              {t('It is the tab in front of this window: the window shows it asleep, with Wake.')}
            </p>
          )}
          <div className="mt-14 flex justify-end gap-8">
            <button type="button" autoFocus className="aq-btn" onClick={() => setAsking(null)}>{t('Cancel')}</button>
            <button type="button" className="aq-btn solid" onClick={() => { setAsking(null); void act.sleep(asking.id) }}>
              <Moon size={12} />{t('Sleep')}
            </button>
          </div>
        </Modal>
      )}
    </section>
  )
}
