import { useQuery } from '@tanstack/react-query'
import { useMemo } from 'react'

import { getJson } from '../../../lib/getJson'
import { useTimeAuto, type TimeAuto } from '../../../lib/timer'
import { projectColor } from '../../../utils/projectColor'
import { clockOf, useHealth } from './health/healthModel'
import type { TimeEntry } from '../../project/timeEntry'
import { post } from './bridge'
import { t } from '../../../i18n/scope/aqua'
import { SquareLines, TITLE_SQUARE, TitlePopover } from './parts'
import { toggleDetail, useDetail } from './detail/detailStore'
import type { TimerSource, WindowPreferences } from './WindowSettings'

const RUNNING_TIMER_REFETCH_MS = 30_000
const TIMER_TOTALS_REFETCH_MS = 60_000

export type ChipState = 'counting' | 'paused' | 'away' | 'off'

/** What the timer says about `project` now. Away first (a notice waits on
 *  you), then counting (a timer of yours or the smart timer runs), then
 *  paused (every open timer of the project is paused), else off. */
export function chipState(project: string, running: TimeEntry[], auto: Pick<TimeAuto, 'working' | 'away'> | undefined): ChipState {
  if (auto?.away.some((a) => a.project === project)) return 'away'
  const open = running.filter((e) => e.project === project && !e.ended_at)
  if (open.some((e) => !e.paused_at) || auto?.working.some((w) => w.project === project)) return 'counting'
  if (open.length) return 'paused'
  return 'off'
}

const WORD: Record<ChipState, string> = {
  counting: t('counting'),
  paused: t('paused'),
  away: t('away'),
  off: t('timer off'),
}

/** The Timer page, in the browser: through the window's bridge, or a new tab. */
export function openTimerPage() {
  const url = `${window.location.origin}/time`
  if (!post({ op: 'open', url })) window.open(url, '_blank', 'noopener')
}

/** The day's summary of every project, counting `source`; the one read of it in this window. */
export function useDaySummary(source: TimerSource) {
  return useQuery({
    queryKey: ['time-summary-all', source],
    queryFn: ({ signal }) => getJson<Summary>(source === 'agents' ? '/api/time/summary?agent_work=true' : '/api/time/summary', signal),
    refetchInterval: TIMER_TOTALS_REFETCH_MS, retry: false, enabled: source !== 'off',
  })
}

/** The day's summary of `project`, counting `source`. */
export function useProjectSummary(project: string, source: TimerSource) {
  return useQuery({
    queryKey: ['time-summary', project, source],
    queryFn: ({ signal }) => getJson<Summary>(`/api/time/summary?project=${encodeURIComponent(project)}${source === 'agents' ? '&agent_work=true' : ''}`, signal),
    refetchInterval: TIMER_TOTALS_REFETCH_MS, retry: false, enabled: !!project && source !== 'off',
  })
}

/** Minutes of one project: today and the last 7 days. */
type ProjectMinutes = { today: number; week: number }
type Summary = { today_min: number; week_min?: number; today_agent_min?: number; per_project_min?: Record<string, ProjectMinutes> }

/**
 * The time square, after the clock and drawn like it: the day's total on
 * top (Σ, so the two squares do not read as two clocks), the current
 * project's time under it with the project's dot. The window preferences
 * choose what each line counts (my work time or the agents'); «off» hides
 * that line, both off hide the square. Its card, the time by project,
 * opens on hover as the clock's does; a click opens the time panel
 * (detail/TimePanel). The reads poll, slowly: this window has no
 * freshness stamp.
 */
export function TimeSquare({ project, prefs, sessionShown }: { project: string; prefs: WindowPreferences; sessionShown: boolean }) {
  const { projectTimer, totalTimer } = prefs
  const running = useQuery({
    queryKey: ['time-running'],
    queryFn: ({ signal }) => getJson<{ running: TimeEntry[] }>('/api/time/running', signal),
    refetchInterval: RUNNING_TIMER_REFETCH_MS, retry: false,
  })
  const mine = useProjectSummary(project, projectTimer)
  const all = useDaySummary(totalTimer)
  const auto = useTimeAuto()
  const state = chipState(project, running.data?.running ?? [], auto.data)
  const timeOf = (source: TimerSource, data: Summary | undefined) => {
    if (source === 'off' || !data) return undefined
    const minutes = source === 'agents' ? data.today_agent_min : data.today_min
    return minutes === undefined ? '—' : clockOf(minutes)
  }
  const expanded = useDetail()?.kind === 'time'
  const total = timeOf(totalTimer, all.data)
  const mineTime = project ? timeOf(projectTimer, mine.data) : undefined
  if (total === undefined && mineTime === undefined) return null
  const totalLine = total !== undefined && <span data-timer-kind="total" data-timer-source={totalTimer}>Σ {total}</span>
  const projectLine = mineTime !== undefined && (
    <span data-timer-kind="project" data-timer-source={projectTimer} className="inline-flex items-center gap-2">
      <span aria-hidden data-project-timer-dot className="size-[6px] rounded-full shrink-0" style={{ backgroundColor: projectColor(project) }} />
      {mineTime}
    </span>
  )
  const label = [
    total !== undefined && `${t('Total today')} ${total}`,
    mineTime !== undefined && `${project} ${mineTime}`,
    WORD[state],
  ].filter(Boolean).join(', ')
  const sources = [
    total !== undefined && `${t('Total timer')}: ${sourceLabel(totalTimer)}`,
    mineTime !== undefined && `${t('Project timer')}: ${sourceLabel(projectTimer)}`,
  ].filter(Boolean).join(' · ')
  return (
    <TitlePopover label={t('Time by project')} hover wide className="text-secondary" data-time-square
      onActivate={(from) => toggleDetail({ kind: 'time' }, from)} control={(_open, activate) => (
      <button type="button" data-nodrag data-title-control data-timer={state} className={`${TITLE_SQUARE} flex-col justify-center`}
        aria-label={label} title={`${label}\n${sources}`} aria-haspopup="dialog" aria-expanded={expanded} onClick={activate}>
        {/* One line left: it takes the top's place, as the clock's time does. */}
        {totalLine ? <SquareLines top={totalLine} small={projectLine || undefined} /> : <SquareLines top={projectLine} />}
      </button>
    )}>
      {() => <TimeCard sessionShown={sessionShown} />}
    </TitlePopover>
  )
}

const sourceLabel = (source: TimerSource) => source === 'agents' ? t('Agent work time') : t('My work time')

/**
 * My work time by project: today and the last 7 days, the sums under them.
 * In the total's card and at the top of the time panel (detail/TimePanel).
 * Read while shown: the same query as the operator's total (and the health
 * day), so no second request when the total counts my time.
 */
export function TimeByProject() {
  const total = useDaySummary('operator').data
  const perProject = total?.per_project_min
  // A project whose seconds round to no minute in either column is left out; the sums stay the server's.
  const rows = useMemo(() => Object.entries(perProject ?? {})
    .filter(([, m]) => m.today > 0 || m.week > 0)
    .sort((a, b) => b[1].today - a[1].today || b[1].week - a[1].week || a[0].localeCompare(b[0])), [perProject])
  return rows.length ? (
    <table className="w-full border-collapse">
      <thead className="text-tertiary">
        <tr><th className="text-left font-normal">{t('Project')}</th><th className="text-right font-normal">{t('Today')}</th><th className="text-right font-normal">{t('7 days')}</th></tr>
      </thead>
      <tbody className="font-mono tabular-nums">
        {rows.map(([code, m]) => (
          <tr key={code} data-timer-card-row={code}>
            <td className="font-sans"><span className="inline-flex items-center gap-4 min-w-0">
              <span aria-hidden className="size-[6px] rounded-full shrink-0" style={{ backgroundColor: projectColor(code) }} />
              <span className="truncate">{code}</span>
            </span></td>
            <td className="text-right">{clockOf(m.today)}</td>
            <td className="text-right">{clockOf(m.week)}</td>
          </tr>
        ))}
      </tbody>
      {total && <tfoot className="font-mono tabular-nums border-t border-border-subtle">
        <tr><td className="font-sans">Σ</td><td className="text-right">{clockOf(total.today_min)}</td><td className="text-right">{total.week_min === undefined ? '—' : clockOf(total.week_min)}</td></tr>
      </tfoot>}
    </table>
  ) : <p className="m-0 text-tertiary">{t('No time in the last 7 days.')}</p>
}

/** The total's card: today and the last 7 days by project, the session, and the way to the Timer page. */
function TimeCard({ sessionShown }: { sessionShown: boolean }) {
  // The session's time read from the health store, not a second live slot: one clock, one set of handlers.
  const health = useHealth()
  return (
    <>
      <span className="flex items-center gap-6"><b>{t('Time by project')}</b><span className="ml-auto text-tertiary">{t('My work time')}</span></span>
      <TimeByProject />
      {sessionShown && health.s.on && <span className="flex items-center gap-6" data-timer-card-session>
        <span className="text-tertiary">{t('Time without a break')}</span><span className="ml-auto font-mono tabular-nums">{clockOf(health.d.run)}</span>
      </span>}
      <button type="button" className="aq-btn line justify-self-start" onClick={openTimerPage}>{t('Open the Timer page')}</button>
    </>
  )
}
