import { useState, type KeyboardEvent } from 'react'
import { LABEL } from '../../components/ui'
import { locale, t } from '../../i18n/scope/aqua'
import { dayMonth } from '../../lib/months'
import { isoDay } from '../../utils/dateUtils'
import { Spark, Strip, TimeAxis } from '../monitor/charts'
import { exerciseName, holdTime, type Exercise, type ExerciseProgress, type ProgressMeasure } from './sportModel'

const INK = 'var(--text-secondary)'
const SECONDS_PER_DAY = 86_400
const n = (v: number) => v.toLocaleString(locale(), { maximumFractionDigits: 1 })
const dateOf = (day: string) => new Date(day + 'T12:00:00')
const stamp = (day: string) => dateOf(day).getTime() / 1000

function measureText(measure: ProgressMeasure) {
  switch (measure) {
    case 'added_1rm': return t('Estimated 1RM from added weight only')
    case 'total_1rm': return t('Estimated 1RM from body weight plus added weight')
    case 'external_1rm': return t('Estimated 1RM from external weight')
    case 'reps': return t('Most repetitions in one set')
    case 'duration': return t('Longest hold')
    case 'distance_time': return t('Distance per week')
  }
}
function measureValue(measure: ProgressMeasure, value: number | null | undefined) {
  if (value == null) return '—'
  if (measure === 'duration') return holdTime(Math.round(value))
  if (measure === 'distance_time') return t('{n} km', { n: n(value) })
  if (measure === 'reps') return t('{n} reps', { n: n(value) })
  return t('{n} kg', { n: n(value) })
}

export function ProgressCell({ progress }: { progress?: ExerciseProgress }) {
  if (!progress || progress.weeks.filter(w => w.value !== null).length < 2) return <>—</>
  const change = progress.change_pct == null ? null : Math.round(progress.change_pct)
  const tone = change && change > 0 ? 'text-status-green' : change && change < 0 ? 'text-status-red' : 'text-tertiary'
  const label = change == null ? '—' : `${change > 0 ? '+' : change < 0 ? '−' : ''}${Math.abs(change)}%`
  return <span className="inline-flex items-center gap-6" title={measureText(progress.measure)}>
    <Spark values={progress.weeks.map(w => w.value)} color={INK} fill={false} points label={t('Progress over eight weeks')} />
    <span className={tone}>{label}</span>
  </span>
}

export function ExerciseProgressChart({ exercise, progress, day, id }: {
  exercise: Exercise; progress: ExerciseProgress; day: string; id: string
}) {
  const [pick, setPick] = useState<string | null>(null)
  const [hover, setHover] = useState<string | null>(null)
  const { weeks, days, measure } = progress
  if (days.length < 2) return <p id={id} className="text-12 text-secondary">{days.length
    ? t('One day recorded. The chart starts with the second day.')
    : t('Record this exercise on two days to see its chart.')}</p>
  const first = weeks[0]!.start
  const from = stamp(first), to = stamp(day)
  const current = hover ?? pick ?? day
  const point = days.find(p => p.day === current)
  const week = weeks.filter(w => w.start <= current).at(-1)
  const bestName = measure === 'distance_time' ? t('Longest run') : measureText(measure)
  const volumeName = measure.endsWith('_1rm') ? t('Weekly volume (known kg × reps)') : measure === 'reps' ? t('Weekly repetitions')
    : measure === 'duration' ? t('Weekly hold time') : t('Distance per week')
  // Plot each full week at its end, and the partial week at the selected date.
  const weeklyTimes = weeks.map((w, i) => {
    if (i === weeks.length - 1) return to
    const end = dateOf(w.start)
    end.setDate(end.getDate() + 6)
    return end.getTime() / 1000
  })
  const fmt = (v: number | null | undefined) => measureValue(measure, v)
  const dailyLine = { name: bestName, values: days.map(p => p.best), color: INK, points: true, marked: days.map(p => p.record) }
  const weeklyLine = { name: volumeName, values: weeks.map(w => w.volume), color: INK, points: true }
  const dayOffset = (key: string) => Math.round((stamp(key) - from) / SECONDS_PER_DAY)
  function select(offset: number) {
    const date = dateOf(first)
    date.setDate(date.getDate() + Math.max(0, Math.min(dayOffset(day), offset)))
    return isoDay(date)
  }
  function move(e: KeyboardEvent) {
    const currentOffset = dayOffset(current)
    const next = { ArrowLeft: currentOffset - 1, ArrowRight: currentOffset + 1, Home: 0, End: dayOffset(day) }[e.key]
    if (next == null) return
    e.preventDefault()
    setHover(null)
    setPick(select(next))
  }
  const description = [dayMonth(dateOf(current)), `${bestName} · ${fmt(point?.best)}`, `${volumeName} · ${fmt(week?.volume)}`,
    point?.record ? t('Personal record') : '', measure === 'distance_time' && week?.pace != null ? t('{p} min/km', { p: holdTime(Math.round(week.pace * 60)) }) : '',
  ].filter(Boolean).join(' · ')
  const common = { from, to, format: fmt, cursor: pick || hover ? stamp(current) : null,
    onCursor: (v: number | null) => setHover(v == null ? null : select(Math.round((v - from) / SECONDS_PER_DAY))) }
  return <figure id={id} aria-label={t('Progress for {name}', { name: exerciseName(exercise) })} className="min-w-0 flex flex-col gap-6">
    <figcaption className="flex flex-wrap items-baseline gap-8">
      <h3 className="font-semibold text-14">{exerciseName(exercise)}</h3><span className={LABEL}>{t('Last 8 weeks')}</span>
    </figcaption>
    <p className="text-12 text-secondary">
      {t('Best now: {value}', { value: fmt(progress.best) })} · {t('One month ago: {value}', { value: fmt(progress.month_best) })} · {t('Streak (days): {n}', { n: progress.streak })} · {t('Last record: {date}', { date: progress.last_record ? dayMonth(dateOf(progress.last_record)) : '—' })}
    </p>
    <div role="slider" tabIndex={0} aria-label={t('Inspect exercise progress')} aria-valuemin={1} aria-valuemax={dayOffset(day) + 1}
      aria-valuenow={dayOffset(current) + 1} aria-valuetext={description} onKeyDown={move}
      className="grid min-w-0 items-center gap-x-8 gap-y-4 focus-visible:outline focus-visible:outline-brand" style={{ gridTemplateColumns: 'auto minmax(0, 1fr)' }}>
      {[{ title: bestName, times: days.map(p => stamp(p.day)), line: dailyLine, height: 96 },
        { title: volumeName, times: weeklyTimes, line: weeklyLine, height: 48 }].map(({ title, times, line, height }) => {
        const max = Math.max(1, ...line.values.map(v => v ?? 0))
        return <ProgressStrip key={title} {...common} title={title} times={times} line={line} height={height} max={max} />
      })}
      <div className="col-start-2 min-w-0"><TimeAxis from={from} to={to} marks={[from, stamp(weeks[Math.floor(weeks.length / 2)]!.start), to]} /></div>
    </div>
    <p className="text-11 font-mono text-secondary">{description}</p>
    {days.some(p => p.record) && <span className="text-11 text-tertiary">{t('Hollow points mark new records.')}</span>}
  </figure>
}

function ProgressStrip({ title, line, times, height, max, ...common }: {
  title: string; line: { name: string; color: string; values: (number | null)[]; points: boolean; marked?: boolean[] }
  times: number[]; height: number; max: number; from: number; to: number; format: (v: number | null | undefined) => string
  cursor: number | null; onCursor: (v: number | null) => void
}) {
  return <>
    <h4 className={`col-span-2 ${LABEL}`}>{title}</h4>
    <div aria-hidden className="flex flex-col justify-between text-10 text-tertiary font-mono" style={{ height }}><span>{common.format(max)}</span><span>{common.format(0)}</span></div>
    <div className="min-w-0"><Strip {...common} title={title} t={times} lines={[line]} height={height} max={max} plotOnly /></div>
  </>
}
