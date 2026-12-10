/**
 * The time panel, opened by the time square's click: the time by project
 * of the square's card (today, 7 days) and under it today's entries, read
 * only; beside them the last seven days as a row each, its bar split by
 * project in the projects' colours and its total at the end, today set
 * against the usual same weekday; and the way to the Timer page.
 *
 * The entries are the Timer page's own read (`['time-entries-all']`, no
 * poll), made while the panel is open; the numbers count again as the
 * Timer page's do, every 10 s while a timer runs, else every minute.
 */

import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'

import { t } from '../../../../i18n/scope/aqua'
import { ErrorBanner } from '../../../../components/states'
import { usePageVisible } from '../../../../hooks/usePageVisible'
import { dayStartOf, useNow } from '../../../../lib/clock'
import { dayMonth } from '../../../../lib/months'
import { getJson } from '../../../../lib/getJson'
import { isoDay } from '../../../../utils/dateUtils'
import { projectColor } from '../../../../utils/projectColor'
import { liveElapsed, type TimeEntry } from '../../../project/timeEntry'
import { build, dayTotals, sameWeekdayAverage } from '../../../time/model'
import { weekdayOf } from '../../../time/parts'
import { clockOf } from '../health/healthModel'
import { StackBar } from '../parts'
import { TimeByProject, openTimerPage } from '../timer'
import type { DetailPanelProps } from './DetailHost'

/** The Timer page's read of every entry, under its key: one cache for both. */
const ENTRIES_KEY = ['time-entries-all'] as const
const NO_ENTRIES: TimeEntry[] = []
/** The Timer page's cadence for its minute numbers: faster while a timer runs. */
const RUNNING_EVERY_MS = 10_000
const IDLE_EVERY_MS = 60_000
/** How many of the same weekdays before today make «usual». */
const USUAL_WEEKS = 4
const SEC_PER_MIN = 60

const DAY_MS = 86_400_000

const timeOfDay = (at: number) => new Date(at).toTimeString().slice(0, 5)

/** Where an entry of today's list starts: the time, after «yesterday» or its date when it started before today. */
function startText(at: number, todayStart: number): string {
  if (at >= todayStart) return timeOfDay(at)
  const day = at >= todayStart - DAY_MS ? t('yesterday') : dayMonth(new Date(at))
  return `${day} ${timeOfDay(at)}`
}

/** «Usually on Sundays»: by today's weekday, Monday first. */
const USUALLY = () => [
  t('usually on Mondays'), t('usually on Tuesdays'), t('usually on Wednesdays'), t('usually on Thursdays'),
  t('usually on Fridays'), t('usually on Saturdays'), t('usually on Sundays'),
]

export default function TimePanel({ nowMs }: Partial<DetailPanelProps> & {
  /** Now, for tests; else the panel's own clock at the Timer page's cadence. */
  nowMs?: number
}) {
  const entries = useQuery({
    queryKey: ENTRIES_KEY,
    queryFn: ({ signal }) => getJson<{ time_entries: TimeEntry[] }>('/api/time-entries?limit=5000', signal),
  })
  const all = entries.data?.time_entries ?? NO_ENTRIES
  const anyOpen = all.some((e) => !e.ended_at && !e.paused_at)
  const ticking = useNow(anyOpen ? RUNNING_EVERY_MS : IDLE_EVERY_MS, !usePageVisible())
  const now = nowMs ?? ticking
  const week = useMemo(() => build(all, [], now, '7'), [all, now])
  const today = week.days[week.days.length - 1]!
  const usual = useMemo(() => {
    const first = all.reduce((min, e) => {
      const at = Date.parse(e.started_at ?? '')
      return Number.isNaN(at) ? min : Math.min(min, at)
    }, Infinity)
    return sameWeekdayAverage(dayTotals(all, now), now, USUAL_WEEKS, Number.isFinite(first) ? isoDay(new Date(first)) : '')
  }, [all, now])
  const todayStart = dayStartOf(now)
  // Every entry with time in today: one running since last night too.
  const todays = useMemo(() => all
    .map((e) => ({ e, from: Date.parse(e.started_at ?? ''), to: e.ended_at ? Date.parse(e.ended_at) : now }))
    .filter(({ from, to }) => !Number.isNaN(from) && from < todayStart + DAY_MS && to >= todayStart)
    .sort((a, b) => a.from - b.from), [all, now, todayStart])
  const totals = week.days.map((day) => Object.values(week.perDay[day] ?? {}).reduce((a, b) => a + b, 0))
  const most = Math.max(1, ...totals)

  return (
    <div className="flex min-w-0 flex-col gap-12" data-time-panel>
      {/* Two columns where the window has room: the numbers and the day's entries, the week beside them. */}
      <div className="grid min-w-0 items-start gap-12 md:grid-cols-2">
        <div className="flex min-w-0 flex-col gap-12">
        <section className="grid gap-4 text-12" aria-label={t('Time by project')}>
          <span className="flex items-center gap-6"><h2 className="m-0 text-13 font-medium">{t('Time by project')}</h2><span className="ml-auto text-tertiary">{t('My work time')}</span></span>
          <TimeByProject />
        </section>
        <section className="flex flex-col gap-6 border-t border-border-subtle pt-10" aria-label={t('Today’s entries')}>
          <h2 className="m-0 text-13 font-medium">{t('Today’s entries')}</h2>
          {entries.isError ? <ErrorBanner title={t('The time entries could not be read')} onRetry={() => void entries.refetch()} hideDismiss /> : todays.length ? (
            <ul className="m-0 grid list-none gap-2 p-0">
              {todays.map(({ e, from, to }) => {
                const open = !e.ended_at
                return (
                  <li key={e.id} data-entry={e.id} className="grid grid-cols-[minmax(0,1fr)_auto_auto_auto] items-center gap-8 text-12">
                    <span className="inline-flex min-w-0 items-center gap-4">
                      <span aria-hidden className="size-[6px] shrink-0 rounded-full" style={{ backgroundColor: projectColor(e.project) }} />
                      <span className="truncate">{e.project}</span>
                    </span>
                    <span className="font-mono text-11 tabular-nums aq-ink2">{startText(from, todayStart)}–{open ? t('now') : timeOfDay(to)}</span>
                    <span className="text-right font-mono text-11 tabular-nums">{clockOf(liveElapsed(e, now) / SEC_PER_MIN)}</span>
                    <span className="inline-flex min-w-[64px] items-center gap-4 text-11">
                      {open && (e.paused_at ? <span className="aq-ink3">{t('paused')}</span> : <><span className="aq-dot working" />{t('Running')}</>)}
                    </span>
                  </li>
                )
              })}
            </ul>
          ) : <p className="m-0 text-11 aq-ink3">{entries.isPending ? '' : t('No time entries today.')}</p>}
        </section>
        </div>
        <section className="flex min-w-0 flex-col gap-6" aria-label={t('The last 7 days')}>
          <h2 className="m-0 text-13 font-medium">{t('The last 7 days')}</h2>
          <ul className="m-0 grid list-none gap-4 p-0">
            {week.days.map((day, i) => {
              const parts = Object.entries(week.perDay[day] ?? {}).filter(([, sec]) => sec > 0).sort((a, b) => b[1] - a[1])
                .map(([code, sec]) => ({ key: code, value: sec, color: projectColor(code) }))
              const minutes = totals[i]! / SEC_PER_MIN
              return (
                <li key={day} data-week-day={day} className="grid grid-cols-[32px_minmax(0,1fr)_48px] items-center gap-8">
                  <span className={`text-11 ${day === today ? 'font-semibold' : 'aq-ink3'}`}>{weekdayOf(day)}</span>
                  <span className="flex h-[8px] min-w-0">
                    {parts.length > 0 && <span className="flex" style={{ width: `${(totals[i]! / most) * 100}%` }}>
                      <StackBar className="h-[8px] w-full" parts={parts}
                        label={parts.map((p) => `${p.key} ${clockOf(p.value / SEC_PER_MIN)}`).join(', ')} />
                    </span>}
                  </span>
                  <span className="text-right font-mono text-11 tabular-nums">{clockOf(minutes)}</span>
                </li>
              )
            })}
          </ul>
          {usual !== undefined && (
            <p className="m-0 text-11 aq-ink3" data-usual title={t('The mean of the {n} same weekdays before today.', { n: USUAL_WEEKS })}>
              {t('Today')} {clockOf(week.todaySec / SEC_PER_MIN)} · {USUALLY()[(new Date(now).getDay() + 6) % 7]} {clockOf(usual / SEC_PER_MIN)}
            </p>
          )}
        </section>
      </div>

      <button type="button" className="aq-btn line self-start" onClick={openTimerPage}>{t('Open the Timer page')}</button>
    </div>
  )
}
