/**
 * The usage square in the title row, after the resource meter: the plan
 * limits of the agents' tools, drawn as the meter draws a resource. One
 * thin bar per tool that has limits, as high as its tightest window (the
 * one closest to the wall), coloured by the meter's own thresholds; a
 * stale reading is drawn muted, with no colour. Hover or focus shows each
 * tool's windows, their resets and when they were read; a click opens the
 * usage panel (detail/). With no tool reporting limits the square is gone.
 *
 * The read is the Usage page's own (`useUsageLimits`, one cache for both),
 * at its cadence; it pauses while the window is hidden, as every poll of
 * the app does (lib/queryClient).
 */

import { Gauge } from 'lucide-react'

import { useMinute } from '../../../lib/clock'
import { useSettingsValues } from '../../../lib/settings'
import { t } from '../../../i18n/scope/aqua'
import { toolName, toolOrder, useUsageLimits, type LimitReading, type LimitWindow, type Limits } from '../../usage/data'
import { clock, windowReset } from '../../usage/time'
import { TITLE_SQUARE, TitlePopover } from './parts'
import { MeterBar, levelFill, meterOptions } from './ResourceMeter'
import { toggleDetail, useDetail } from './detail/detailStore'

/** The windows a reading may hold, shortest first. */
const WINDOWS = ['five_hour', 'seven_day'] as const
type WindowKey = typeof WINDOWS[number]

const WINDOW_WORD: Record<WindowKey, () => string> = { five_hour: () => t('5-hour limit'), seven_day: () => t('Weekly limit') }
const WINDOW_SHARE: Record<WindowKey, (pct: number) => string> = {
  five_hour: (pct) => t('{pct}% of 5 hours', { pct }),
  seven_day: (pct) => t('{pct}% of the week', { pct }),
}

/** A tool's bar: its tightest window still running, or none when every window has reset since the reading. */
export interface UsageBar {
  tool: string
  reading: LimitReading
  tightest: { key: WindowKey; used: number } | null
}

/** The bars of the tools that report limits, in the tools' order; a tool with no window draws none. */
export function usageBars(limits: Limits | undefined): UsageBar[] {
  return Object.entries(limits ?? {})
    .filter(([, reading]) => WINDOWS.some((key) => reading[key]))
    .sort(([a], [b]) => toolOrder(a) - toolOrder(b))
    .map(([tool, reading]) => {
      let tightest: UsageBar['tightest'] = null
      for (const key of WINDOWS) {
        const w = reading[key]
        if (!w || w.expired || w.used == null) continue
        if (!tightest || w.used > tightest.used) tightest = { key, used: w.used }
      }
      return { tool, reading, tightest }
    })
}

const rounded = (used: number) => Math.round(used)
const readAt = (reading: LimitReading) => reading.read_at_text || clock(reading.read_at)

/** «Claude Code 54% of the week», with the reading's time when it is old. */
function barWords({ tool, reading, tightest }: UsageBar): string {
  const share = tightest ? WINDOW_SHARE[tightest.key](rounded(tightest.used)) : t('no reading since the reset')
  const words = `${toolName(tool)} ${share}`
  return reading.stale ? `${words}, ${t('an old reading from {time}', { time: readAt(reading) })}` : words
}

export function UsageSquare() {
  const bars = usageBars(useUsageLimits().data?.limits)
  const options = meterOptions(useSettingsValues())
  const expanded = useDetail()?.kind === 'usage'
  if (!bars.length) return null
  return (
    <TitlePopover label={t('Usage')} hover wide className="text-secondary" data-usage-square
      onActivate={(from) => toggleDetail({ kind: 'usage' }, from)} control={(_open, activate) => (
      <button type="button" data-nodrag data-title-control className={TITLE_SQUARE}
        aria-label={t('Usage: {tools}', { tools: bars.map(barWords).join(', ') })} aria-haspopup="dialog" aria-expanded={expanded} onClick={activate}>
        <span aria-hidden="true" data-usage-bars className="inline-flex items-center gap-[2px] self-stretch">
          <Gauge size={9} strokeWidth={2} />
          <span className="flex gap-[2px] self-stretch py-[2px]">
            {bars.map(({ tool, reading, tightest }) => {
              const level = tightest?.used ?? null
              return <MeterBar key={tool} level={level} fill={reading.stale ? 'var(--text-secondary)' : levelFill(level, options)}
                className={`h-full ${reading.stale || level == null ? 'opacity-40' : ''}`} data-usage-bar />
            })}
          </span>
        </span>
      </button>
    )}>
      {() => <UsageCard bars={bars} />}
    </TitlePopover>
  )
}

/** The card: per tool, each window's share, its reset, and when it was read. */
function UsageCard({ bars }: { bars: UsageBar[] }) {
  const now = new Date(useMinute())
  return <>
    {bars.map(({ tool, reading }) => (
      <section key={tool} aria-label={toolName(tool)} data-usage-tool={tool} className={`grid gap-2 ${reading.stale ? 'opacity-60' : ''}`}>
        <div className="flex justify-between gap-8">
          <span className="font-medium">{toolName(tool)}</span>
          <span className="whitespace-nowrap text-tertiary">{t('read {time}', { time: readAt(reading) })}</span>
        </div>
        {WINDOWS.map((key) => {
          const w = reading[key]
          return w && <WindowRow key={key} word={WINDOW_WORD[key]()} w={w} reset={windowReset(w, now, key === 'seven_day')} />
        })}
      </section>
    ))}
  </>
}

function WindowRow({ word, w, reset }: { word: string; w: LimitWindow; reset: string }) {
  return <dl className="m-0 grid grid-cols-[minmax(0,1fr)_auto] gap-x-8">
    <dt className="text-tertiary">{word}</dt>
    <dd className="m-0 whitespace-nowrap font-mono">{w.expired || w.used == null ? '—' : `${rounded(w.used)}%`}</dd>
    <dd className="col-span-2 m-0 text-tertiary">{reset}</dd>
  </dl>
}
