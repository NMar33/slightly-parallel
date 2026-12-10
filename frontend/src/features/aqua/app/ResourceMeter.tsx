import { Cpu, MemoryStick, Thermometer, Wifi } from 'lucide-react'

import { pct, rate, useMonitorNow, type Sample } from '../../../lib/monitor'
import { useSettingsValues } from '../../../lib/settings'
import { t } from '../../../i18n/scope/aqua'
import { TITLE_SQUARE, TitlePopover } from './parts'
import { toggleDetail, useDetail } from './detail/detailStore'

const icons = [Thermometer, Cpu, MemoryStick, Wifi]
type Levels = readonly [number | null, number | null, number | null, number | null]

const DEFAULT_YELLOW = 75
const DEFAULT_RED = 90

export type BarOptions = {
  color?: boolean
  yellow?: number
  red?: number
  greenEnabled?: boolean
  yellowEnabled?: boolean
  redEnabled?: boolean
}

/** A level's colour on the meter: the operator's thresholds (Settings), calm under yellow; no colour without a level. */
export function levelFill(level: number | null, { color = true, yellow = DEFAULT_YELLOW, red = DEFAULT_RED, greenEnabled = true, yellowEnabled = true, redEnabled = true }: BarOptions): string {
  if (!color || level == null) return 'var(--text-secondary)'
  if (level >= red && redEnabled) return 'var(--status-red)'
  if (level >= yellow && yellowEnabled) return 'var(--status-amber)'
  if (greenEnabled) return 'var(--status-green)'
  return 'var(--text-secondary)'
}

/** One thin bar of the meter, filled to `level` percent; its height comes from `className`. */
export function MeterBar({ level, fill, className, ...data }: { level: number | null; fill: string; className: string } & { [key: `data-${string}`]: true }) {
  return (
    <span className={`flex w-[2px] items-end overflow-hidden rounded-sm bg-border-strong ${className}`}>
      <span {...data} className="w-full" style={{ backgroundColor: fill, height: Math.max(0, Math.min(100, level ?? 0)) + '%' }} />
    </span>
  )
}

export function ResourceBars({ levels, ...options }: { levels: Levels } & BarOptions) {
  return (
    <span aria-hidden="true" data-resource-bars className="inline-grid grid-flow-col grid-rows-2 gap-x-[4px] gap-y-[2px]">
      {icons.map((Icon, i) => {
        const level = levels[i]
        return <span key={i} className={`flex items-center gap-[2px] ${level == null ? 'opacity-40' : ''}`}>
          <Icon size={9} strokeWidth={2} />
          <MeterBar level={level} fill={levelFill(level, options)} className="h-[8px]" data-resource-bar />
        </span>
      })}
    </span>
  )
}

/** The meter's colours as the operator set them in Settings. */
export function meterOptions(values: Record<string, unknown> | undefined): BarOptions {
  const yellow = values?.['terminal.resource_yellow']
  const red = values?.['terminal.resource_red']
  return {
    color: values?.['terminal.resource_color'] !== false,
    greenEnabled: values?.['terminal.resource_green_enabled'] !== false,
    yellowEnabled: values?.['terminal.resource_yellow_enabled'] !== false,
    redEnabled: values?.['terminal.resource_red_enabled'] !== false,
    yellow: typeof yellow === 'number' ? yellow : DEFAULT_YELLOW,
    red: typeof red === 'number' ? red : DEFAULT_RED,
  }
}

const totalRate = (sample: Sample | null | undefined) => sample?.net_rx == null && sample?.net_tx == null
  ? null
  : (sample.net_rx ?? 0) + (sample.net_tx ?? 0)

export function ResourceMeter() {
  const values = useSettingsValues()
  if (values?.['terminal.resource_meter'] === false) return null
  return <LiveResourceMeter {...meterOptions(values)} />
}

/** The meter: hover or focus shows the numbers now; a click opens the resources panel (detail/). */
function LiveResourceMeter(options: BarOptions) {
  const { data } = useMonitorNow()
  const expanded = useDetail()?.kind === 'resources'
  if (!data?.enabled) return null
  const s = data.sample
  const traffic = totalRate(s)
  // NIC link speeds are unavailable. Use the recent peak with a 1 MiB/s floor.
  const netScale = Math.max(1024 ** 2, traffic ?? 0, ...data.spark.map((sample) => totalRate(sample) ?? 0))
  const rows = [
    [t('Temperature'), s?.temp_c == null ? '—' : Math.round(s.temp_c) + ' °C'],
    [t('CPU'), pct(s?.cpu)],
    [t('Memory'), pct(s?.mem_pct)],
    [t('Network'), traffic == null ? '—' : '↓ ' + rate(s?.net_rx) + '  ↑ ' + rate(s?.net_tx)],
  ]
  const levels: Levels = [s?.temp_c ?? null, s?.cpu ?? null, s?.mem_pct ?? null, traffic == null ? null : traffic / netScale * 100]
  return (
    <TitlePopover label={t('System resources')} hover className="text-secondary" data-resource-meter
      onActivate={(from) => toggleDetail({ kind: 'resources' }, from)} control={(_open, activate) => (
      <button type="button" data-nodrag data-title-control className={TITLE_SQUARE} aria-label={t('System resources')}
        aria-haspopup="dialog" aria-expanded={expanded} onClick={activate}>
        <ResourceBars levels={levels} {...options} />
      </button>
    )}>
      {() => <dl className="m-0 grid gap-4">
        {rows.map(([label, value]) => <div key={label} className="flex justify-between gap-8">
          <dt className="text-tertiary">{label}</dt><dd className="m-0 whitespace-nowrap font-mono">{value}</dd>
        </div>)}
      </dl>}
    </TitlePopover>
  )
}
