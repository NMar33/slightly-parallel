/**
 * The clock's panel, opened by the clock square's click: the time zones
 * the clock card keeps, at an hour the operator slides to, and the month
 * of the operator's work across every project, from the Calendar page's
 * own parts. A day picked shows beside the month (under it in a narrow
 * window): what is on it — tasks due, planned or coming back, repeating
 * ones drawn ahead — its work, its time by project, its chats. Read only:
 * nothing is added or edited here.
 *
 * Nothing ticks: the panel reads the time once, when it opens. The month
 * is the Calendar page's read of the same range (no polling).
 */

import { useCallback, useContext, useId, useMemo, useState } from 'react'

import { t } from '../../../../i18n/scope/aqua'
import { ErrorBanner, LoadingSkeleton } from '../../../../components/states'
import { hoursMinutes, dayMonthIn, hoursApart } from '../../../../lib/zoneTime'
import { MINUTE_MS } from '../../../../utils/dateUtils'
import { useCalendar } from '../../../calendar/data'
import { DayPanel, MonthGrid, MonthNav } from '../../../calendar/month/parts'
import { isoToday, itemsByDay, monthGrid, monthOf, shiftMonth, withRepeats, type CalSession, type CalTask, type DayItem, type Layer } from '../../../calendar/model'
import { densityMax } from '../../../calendar/pills'
import { cityOf, distanceText } from '../Clock'
import { useSessions } from '../api'
import { DashboardRecord } from '../dashboard'
import { useElementWidth } from '../../../../hooks/useElementWidth'
import { useWindowPreferences } from '../WindowSettings'
import { closeDetail } from './detailStore'
import type { DetailPanelProps } from './DetailHost'

/** How far the slider reaches either side of now. */
const SPAN_MINUTES = 12 * 60
/** The slider's step. */
const STEP_MINUTES = 15
/** What the month shows on its days: the tasks by their dates, the entries, the milestones. */
const LAYERS: Layer[] = ['due', 'planned', 'resurface', 'entries', 'milestones']
/** The narrowest the month gets beside the picked day; narrower, the day goes under it. */
const MONTH_MIN_WIDTH = 360
/** Below this width the month's item lines would be cut to a few letters: the month shows density only. */
const COMPACT_BELOW = 720
const NO_DAYS = { sessions: 0, commits: 0, lines: 0, hours: 0 }

export default function ClockPanel({ openChat, hasChat, nowMs }: Pick<DetailPanelProps, 'openChat' | 'hasChat'> & {
  /** Now, for tests; the panel reads the clock once when it opens. */
  nowMs?: number
}) {
  const [opened] = useState(() => nowMs ?? Date.now())
  return (
    <div className="flex min-w-0 flex-col gap-12" data-clock-panel>
      <ZoneStrip nowMs={opened} />
      <WorkMonth nowMs={opened} openChat={openChat} hasChat={hasChat} />
    </div>
  )
}

/**
 * The clock card's zones (the window preference `clockZones`) side by
 * side, at the time the slider says here: now to start, up to half a day
 * either side, each zone's time and its distance worked out on the spot.
 */
function ZoneStrip({ nowMs }: { nowMs: number }) {
  const { prefs } = useWindowPreferences()
  const zones = prefs.clockZones
  const [offset, setOffset] = useState(0)
  const at = nowMs + offset * MINUTE_MS
  const time = hoursMinutes(at)
  const id = useId()
  const reach = t('{n} h', { n: hoursApart(SPAN_MINUTES) })
  // The heading reads like the panel's other sections; the slider only when there is a zone to move.
  return (
    <section aria-label={t('Time zones')} className="flex flex-col gap-6 border-b border-border-subtle pb-10">
      <h2 className="m-0 text-13 font-medium">{t('Time zones')}</h2>
      {zones.length ? <>
        <div className="flex items-center gap-8">
          <label htmlFor={id} className="sr-only">{t('Time here')}</label>
          <output htmlFor={id} data-zone-here className="tabular-nums text-13">{t('When it is {time} here', { time })}</output>
          <span className="text-11 aq-ink3">{dayMonthIn(at)}</span>
          {offset !== 0 && <button type="button" className="aq-btn line ml-auto" onClick={() => setOffset(0)}>{t('Back to now')}</button>}
        </div>
        <input id={id} type="range" min={-SPAN_MINUTES} max={SPAN_MINUTES} step={STEP_MINUTES} value={offset}
          onChange={(event) => setOffset(event.currentTarget.valueAsNumber)} aria-valuetext={`${time}, ${dayMonthIn(at)}`}
          className="w-full accent-[var(--aq-accent)]" />
        {/* The ends and now, under the track, as the limit panel marks its slider. */}
        <div className="flex justify-between px-[7px] font-mono text-11 aq-ink3" aria-hidden="true">
          <span>{t('{n} h', { n: hoursApart(-SPAN_MINUTES) })}</span>
          <span className={offset === 0 ? 'font-semibold text-[var(--aq-accent)]' : ''}>{t('now')}</span>
          <span>{reach}</span>
        </div>
        <ul className="m-0 grid list-none grid-cols-[repeat(auto-fill,minmax(160px,1fr))] gap-8 p-0" aria-label={t('Time zones')}>
          {zones.map((zone) => (
            <li key={zone} data-clock-zone={zone} className="flex min-w-0 flex-col rounded-[6px] border border-border-subtle px-10 py-6">
              <span className="truncate aq-ink2" title={zone}>{cityOf(zone)}</span>
              <span className="font-mono tabular-nums text-13">{hoursMinutes(at, zone)}</span>
              <span className="text-11 aq-ink3">{distanceText(at, zone)}</span>
            </li>
          ))}
        </ul>
      </> : <p className="m-0 aq-ink3">{t('No other time zones: the clock’s card adds them.')}</p>}
    </section>
  )
}

/**
 * The month of the operator's work, every project, from the Calendar
 * page's parts: the density of each day, what is on it, and the picked day
 * (today to start). A chat picked brings its terminal tab to the front; a
 * task opens in the window's dashboard view where there is one.
 */
function WorkMonth({ nowMs, openChat, hasChat }: { nowMs: number } & Pick<DetailPanelProps, 'openChat' | 'hasChat'>) {
  const today = isoToday(new Date(nowMs))
  const [month, setMonth] = useState(() => monthOf(today))
  const [sel, setSel] = useState(today)
  const weeks = useMemo(() => monthGrid(month), [month])
  const first = weeks[0]![0]!
  const last = weeks[weeks.length - 1]![6]!
  const cal = useCalendar('all', first, last)
  const data = cal.data
  const byDay = useMemo(() => data ? withRepeats(itemsByDay(data, first, last, LAYERS), data.tasks, first, last) : new Map<string, DayItem[]>(), [data, first, last])
  const max = useMemo(() => data ? densityMax(data.days) : NO_DAYS, [data])
  const openRecord = useContext(DashboardRecord)
  // The window's tab list, the query it already holds: a chat whose tab opens meanwhile becomes a button.
  const { sessions } = useSessions()
  const opens = useCallback((s: CalSession) => hasChat(s.agent_id), [hasChat, sessions]) // eslint-disable-line react-hooks/exhaustive-deps
  // Only what opens something is a button: a task where the window has its dashboard view; entries and milestones are text here.
  const pills = {
    showProject: true,
    onTask: openRecord ? (task: CalTask) => { closeDetail('yield'); openRecord(task.id) } : undefined,
  }
  const [box, width] = useElementWidth<HTMLElement>(COMPACT_BELOW)
  // Narrow: the month as density only, the picked day's list under it (item lines would be cut to a few letters).
  const compact = width < COMPACT_BELOW
  return (
    <section ref={box} aria-label={t('Calendar')} className="flex min-w-0 flex-col gap-10">
      <MonthNav month={month} today={today} onPick={setMonth} onStep={(n) => setMonth(shiftMonth(month, n))}
        onToday={() => { setMonth(monthOf(today)); setSel(today) }} />
      {cal.isLoading && !data && <LoadingSkeleton variant="card" count={1} />}
      {cal.isError && <ErrorBanner title={t('Could not read the calendar')} hideDismiss />}
      {data && (
        <div className="flex flex-wrap items-start gap-12">
          <div className="flex flex-1 flex-col" style={{ minWidth: `min(100%, ${MONTH_MIN_WIDTH}px)` }}>
            <MonthGrid weeks={weeks} month={month} today={today} sel={sel} byDay={byDay} days={data.days} max={max} compact={compact}
              showFacts sprints={[]} onPick={(day) => setSel(sel === day ? '' : day)} {...pills} />
            <span className="mt-6 text-10 font-mono text-tertiary">{t('bars under each day: chats · commits · lines · hours')}</span>
          </div>
          {sel && (
            <DayPanel day={sel} today={today} items={byDay.get(sel) ?? []} facts={data.days[sel]} sessions={data.sessions}
              onClose={() => setSel('')} onSession={(s) => openChat(s.agent_id)} opens={opens} byProject escCloses={false} wide={compact} {...pills} />
          )}
        </div>
      )}
    </section>
  )
}
