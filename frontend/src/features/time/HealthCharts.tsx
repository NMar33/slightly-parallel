import { useMemo, useState, type KeyboardEvent } from 'react'
import { locale, t } from '../../i18n/scope/views'
import { dayMonth } from '../../lib/months'
import type { HealthDay } from '../aqua/app/health/history'
import { Strip, TimeAxis, type Line } from '../monitor/charts'
import type { SportHistory } from '../sport/SportTracker'
import { formatDuration } from '../project/timeEntry'

type Value = number | null | undefined
const hours = (min: Value) => min == null ? '—' : formatDuration(Math.round(min * 60))
const units = (v: Value) => v == null ? '—' : v.toLocaleString(locale(), { maximumFractionDigits: 2 })
const peak = (lines: Line[]) => Math.max(0, ...lines.flatMap(line => line.values.map(v => v ?? 0)))

/** A strip needs adjacent readings to draw a segment. Keep an isolated reading visible in its legend. */
function lastUnconnectedReading(values: Line['values']) {
  let last: number | null = null
  for (let i = 0; i < values.length; i++) {
    if (values[i] == null) continue
    if (last === i - 1) return null
    last = i
  }
  return last
}

/** Two equal intervals ending on whole minutes or hours. */
function timeScale(max: number) {
  const hour = 60
  const step = max <= 10 ? 2 : max <= hour ? 10 : max <= 2 * hour ? 30
    : max <= 12 * hour ? hour : max <= 24 * hour ? 2 * hour : 6 * hour
  return Math.max(step, Math.ceil(max / step) * step)
}

interface PlotProps {
  name: string
  lines: Line[]
  times: number[]
  max: number
  height: number
  format: (value: Value) => string
  index: number | null
  onPick: (index: number) => void
  onHover: (index: number | null) => void
  description: string
  muteEmpty?: boolean
}

function DailyPlot({ name, lines, times, max, height, format, index, onPick, onHover, description, muteEmpty }: PlotProps) {
  const [hidden, setHidden] = useState<string[]>([])
  const empty = useMemo(() => new Set(muteEmpty
    ? lines.filter(line => !line.values.some(value => value != null && value > 0)).map(line => line.name)
    : []), [lines, muteEmpty])
  const visible = useMemo(() => lines.filter(line => !empty.has(line.name) && !hidden.includes(line.name)), [lines, empty, hidden])
  const last = times.length - 1
  const chosen = index ?? last
  const nearest = (time: number) => times.reduce((best, v, i) => Math.abs(v - time) < Math.abs(times[best]! - time) ? i : best, 0)
  function keyDown(event: KeyboardEvent) {
    let next: number
    switch (event.key) {
      case 'ArrowRight': case 'ArrowUp': next = Math.min(last, chosen + 1); break
      case 'ArrowLeft': case 'ArrowDown': next = Math.max(0, chosen - 1); break
      case 'Home': next = 0; break
      case 'End': next = last; break
      default: return
    }
    event.preventDefault()
    onPick(next)
  }
  return (
    <>
      <div className="col-span-2 flex items-baseline flex-wrap gap-x-12 gap-y-2">
        <h3 className="text-11 font-mono uppercase text-tertiary">{name}</h3>
        {lines.map(line => {
          const noData = empty.has(line.name)
          const on = !noData && !hidden.includes(line.name)
          const isolated = on && index == null ? lastUnconnectedReading(line.values) : null
          const reading = isolated == null ? undefined
            : `${format(line.values[isolated])} · ${dayMonth(new Date(times[isolated]! * 1000))}`
          return <button key={line.name} type="button" aria-pressed={on} aria-label={line.name} disabled={noData}
            aria-description={reading}
            title={noData ? t('No data in these weeks') : undefined}
            className={`inline-flex h-20 items-center gap-4 rounded-pill border border-border-subtle px-8 text-11 enabled:hover:text-primary ${noData ? 'text-tertiary' : on ? 'text-secondary' : 'text-tertiary line-through'}`}
            onClick={() => setHidden(previous => on ? [...previous, line.name] : previous.filter(key => key !== line.name))}>
            <span aria-hidden className={`w-12 border-t-2 ${line.dashed ? 'border-dashed' : ''}`} style={{ borderColor: noData ? 'currentColor' : line.color }} />
            {line.name}{(index != null || reading) && <span className="font-mono tabular-nums">{index != null ? format(line.values[index]) : reading}</span>}
          </button>
        })}
      </div>
      <div aria-hidden className="flex flex-col justify-between text-10 font-mono text-tertiary tabular-nums">
        <span>{format(max)}</span><span>{format(max / 2)}</span><span>{format(0)}</span>
      </div>
      <div role="slider" tabIndex={0} aria-label={name} aria-valuemin={1} aria-valuemax={times.length}
        aria-valuenow={chosen + 1} aria-valuetext={description} className="min-w-0 focus-visible:outline focus-visible:outline-brand"
        onKeyDown={keyDown} onFocus={() => onPick(chosen)} onPointerDown={event => {
          const box = event.currentTarget.getBoundingClientRect()
          if (box.width) onPick(nearest(times[0]! + (times[last]! - times[0]!) * (event.clientX - box.left) / box.width))
        }}>
        <Strip plotOnly title={name} t={times} lines={visible} from={times[0]!} to={times[last]!} height={height}
          max={max} format={format} cursor={index == null ? null : times[index]}
          onCursor={time => onHover(time == null ? null : nearest(time))} />
      </div>
    </>
  )
}

export function HealthCharts({ days, totals, rows, sport }: {
  days: string[]; totals: Record<string, number>; rows: Map<string, HealthDay>
  sport: SportHistory | null
}) {
  const times = useMemo(() => days.map(day => new Date(`${day}T00:00:00`).getTime() / 1000), [days])
  const timeLines = useMemo<Line[]>(() => [
    { name: t('Time worked'), color: 'var(--brand)', values: days.map(day => (totals[day] ?? 0) / 60) },
    { name: t('Longest stretch'), color: 'var(--status-info)', values: days.map(day => rows.get(day)?.longest_min ?? null) },
    { name: t('Yellow and red zones'), color: 'var(--status-amber)', values: days.map(day => {
      const row = rows.get(day)
      return row ? row.yellow_min + row.red_min : null
    }) },
  ], [days, rows, totals])
  const activity = useMemo<Line[]>(() => {
    const lines: Line[] = [{ name: t('Activity units'), color: 'var(--status-purple)',
      values: days.map(day => sport?.units[day] ?? null) }]
    if (sport?.goal != null) lines.push({ name: t('Daily goal'), color: 'var(--text-secondary)', dashed: true, values: days.map(() => sport.goal) })
    return lines
  }, [days, sport])
  const [picked, setPicked] = useState<number | null>(null)
  const [hover, setHover] = useState<number | null>(null)
  const index = hover ?? picked
  const current = index ?? times.length - 1
  const date = dayMonth(new Date(times[current]! * 1000))
  const description = [date, ...timeLines.map(l => `${l.name} ${hours(l.values[current])}`),
    ...activity.map(l => `${l.name} ${units(l.values[current])}`)].join(' · ')
  const common = { times, index, description, onPick: (i: number) => { setHover(null); setPicked(i) }, onHover: setHover }
  const maxUnits = peak(activity)
  const unitStep = 10 ** Math.floor(Math.log10(Math.max(1, maxUnits)))
  const marks = times.filter((_, i) => i % 7 === 0 || i === times.length - 1)
  return (
    <figure className="flex flex-col gap-8 min-w-0">
      <figcaption className="flex items-baseline flex-wrap gap-8">
        <h2 className="text-16 font-semibold text-primary">{t('Work and breaks')}</h2>
        <span className="text-11 font-mono text-tertiary">{t('Last 4 weeks')}</span>
        {index != null && <span className="text-11 font-mono text-secondary">{date}</span>}
      </figcaption>
      <div className="grid gap-x-8 gap-y-4" style={{ gridTemplateColumns: 'auto minmax(0, 1fr)' }}>
        <DailyPlot {...common} name={t('Work time')} lines={timeLines} muteEmpty format={hours} max={timeScale(peak(timeLines))} height={96} />
        <DailyPlot {...common} name={t('Physical activity')} lines={activity} format={units}
          max={Math.max(1, Math.ceil(maxUnits / unitStep) * unitStep)} height={48} />
        <div className="col-start-2 min-w-0"><TimeAxis from={times[0]!} to={times[times.length - 1]!} marks={marks} /></div>
      </div>
    </figure>
  )
}
