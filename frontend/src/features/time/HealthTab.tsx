import { lazy, Suspense, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'

import { HealthCharts } from './HealthCharts'
import { StatTile } from '../../components/StatTile'
import { ErrorBanner, LoadingSkeleton } from '../../components/states'
import { LABEL } from '../../components/ui'
import { locale, t } from '../../i18n/scope/views'
import { getJson } from '../../lib/getJson'
import { HISTORY_URL, type HealthDay } from '../aqua/app/health/history'
import type { SportHistory } from '../sport/SportTracker'
import { formatDuration, type TimeEntry } from '../project/timeEntry'
import { daysBack, dayTotals } from './model'

const WEEK = 7
const CHART_DAYS = 4 * WEEK
const DASH = '—'
const duration = (minutes: number) => formatDuration(Math.round(minutes * 60))
const SportTracker = lazy(() => import('../sport/SportTracker').then(module => ({ default: module.SportTracker })))

export function HealthTab({ entries, nowMs, timeError, retryTime }: {
  entries?: TimeEntry[]; nowMs: number; timeError: boolean; retryTime: () => void
}) {
  const history = useQuery({ queryKey: ['time-health-days'], refetchOnWindowFocus: true, queryFn: ({ signal }) => getJson<{ days: HealthDay[] }>(HISTORY_URL, signal) })
  const days = useMemo(() => daysBack(nowMs, CHART_DAYS), [nowMs])
  const totals = useMemo(() => dayTotals(entries ?? [], nowMs), [entries, nowMs])
  const rows = useMemo(() => new Map(history.data?.days.map(row => [row.date, row])), [history.data])
  const week = days.slice(-WEEK).flatMap(day => rows.has(day) ? [rows.get(day)!] : [])
  const sum = (field: 'stretch_min' | 'stretches') => week.reduce((total, row) => total + row[field], 0)
  const breakDays = week.filter(row => row.breaks_version === 2)
  const breakCount = breakDays.reduce((n, row) => n + row.breaks, 0)
  const breakMinutes = breakDays.reduce((n, row) => n + row.break_min, 0)
  const stretches = sum('stretches')
  const [weekUnits, setWeekUnits] = useState<number | null>(null)
  const [sportHistory, setSportHistory] = useState<SportHistory | null>(null)
  return (
    <>
      {history.isError && <ErrorBanner title={t('The health history could not be read')} onRetry={() => void history.refetch()} hideDismiss />}
      {timeError && <ErrorBanner title={t('The time entries could not be read')} onRetry={retryTime} hideDismiss />}
      {entries && !history.isLoading
        ? <HealthCharts days={days} rows={rows} totals={totals} sport={sportHistory} />
        : !timeError && <LoadingSkeleton variant="card" count={1} />}
      <section className="@container flex flex-col gap-8">
        <div className="flex items-baseline flex-wrap gap-8">
          <h2 className={LABEL}>{t('Last 7 days')}</h2>
          {history.data && week.length < WEEK && <span className="text-11 text-tertiary">
            {t('Days with health history: {count} of 7', { count: week.length })}
          </span>}
        </div>
        <div className="grid grid-cols-1 @[330px]:grid-cols-2 @[670px]:grid-cols-4 gap-10">
          <StatTile label={t('Breaks')} value={breakDays.length ? breakCount : DASH} sub={breakDays.length ? duration(breakMinutes) : undefined}
            title={t('Breaks within one day, up to three hours each')} />
          <StatTile label={t('Average stretch')} value={stretches ? duration(sum('stretch_min') / stretches) : DASH} />
          <StatTile label={t('Longest stretch')} value={stretches ? duration(Math.max(...week.map(row => row.longest_min))) : DASH} />
          <StatTile label={t('Activity units')} value={weekUnits?.toLocaleString(locale()) ?? DASH} />
        </div>
      </section>
      <Suspense fallback={<LoadingSkeleton variant="card" count={1} />}>
        <SportTracker onWeekUnits={setWeekUnits} onHistory={setSportHistory} />
      </Suspense>
    </>
  )
}
