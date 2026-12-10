/**
 * The resources panel, opened by the resource meter's click: what the
 * Monitor page shows first, in the window. The tiles of the reading now,
 * then the charts of CPU, memory, temperature, network and Slightly
 * Parallel's own memory over the span picked (the last hour to start).
 *
 * Under them, the window's tabs by what they use (TerminalUsage).
 *
 * The reads are the Monitor page's own: the reading now is the query the
 * meter already polls (no second request), the series polls at the page's
 * cadence for its span, and only while the panel is open; so does the
 * tabs' usage, every 10 s.
 */

import { useMemo, useState } from 'react'

import { t } from '../../../../i18n/scope/aqua'
import { useMonitorNow, useMonitorSeries, type Range } from '../../../../lib/monitor'
import { TimeAxis } from '../../../monitor/charts'
import { RangePicker, StripFor, Tiles, measuresFor } from '../../../monitor/parts'
import type { DetailPanelProps } from './DetailHost'
import { TerminalUsage } from './TerminalUsage'

/** The Monitor page's strips this panel draws: the machine's load and the server's own memory. */
const SHOWN = new Set(['cpu', 'mem', 'temp', 'net', 'self'])
/** The span the charts open on. */
const FIRST_RANGE: Range = '1h'
/** Two or three tiles a row (six or five of them): a row never ends with one alone, and each keeps its 160 px spark. */
const TILE_GRID = 'grid gap-10 grid-cols-2 sm:grid-cols-3'
/** A strip's height, as on the Monitor page. */
const STRIP_HEIGHT = 56

export default function ResourcesPanel({ front, openTab }: DetailPanelProps) {
  const now = useMonitorNow().data
  const [range, setRange] = useState<Range>(FIRST_RANGE)
  const series = useMonitorSeries(range).data
  const [cursor, setCursor] = useState<number | null>(null)
  const measures = useMemo(() => measuresFor(series).filter((m) => SHOWN.has(m.id)), [series])
  if (!now) return null
  if (!now.enabled) return <p className="m-0 aq-ink3">{t('The monitor is off.')}</p>
  return (
    <div className="flex min-w-0 flex-col gap-10" data-resources-panel>
      <Tiles now={now} grid={TILE_GRID} />
      <section className="flex min-w-0 flex-col gap-10 rounded-card border border-border-subtle p-12" aria-label={t('Over the last')}>
        <div className="flex flex-wrap items-center gap-8">
          <span className="text-13 font-medium text-primary">{t('Over the last')}</span>
          <RangePicker range={range} onRange={setRange} />
        </div>
        {series && measures.map((m) => (
          <StripFor key={m.id} m={m} series={series} cursor={cursor} onCursor={setCursor} height={STRIP_HEIGHT} />
        ))}
        {series && <TimeAxis from={series.from} to={series.to} />}
      </section>
      <TerminalUsage front={front} openTab={openTab} />
    </div>
  )
}
