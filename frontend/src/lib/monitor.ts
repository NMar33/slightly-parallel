/**
 * The system monitor, read (backend sysmon.py, /api/monitor/*).
 *
 * `useMonitorNow` is the one live poll: the top bar and the page share it,
 * at the sampler's own interval (never faster than 2 s), and it stops while
 * the tab is hidden. Everything else is read on demand.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { toast } from '../components/primitives'
import { usePageVisible } from '../hooks/usePageVisible'
import { getJson, postJson } from './getJson'
import { SETTINGS_QUERY_KEY, saveSettings, useSettingsValues } from './settings'
import { dayMonth } from './months'

const MONITOR_EVENTS_REFETCH_MS = 30_000
const MONITOR_STORAGE_REFETCH_MS = 60_000

interface Disk { mount: string; used: number; total: number }

export interface Sample {
  ts: number
  cpu?: number | null
  load1?: number | null
  mem_used?: number | null
  mem_total?: number | null
  mem_pct?: number | null
  swap_used?: number | null
  swap_total?: number | null
  disk_pct?: number | null
  disk_free?: number | null
  disk_read?: number | null
  disk_write?: number | null
  net_rx?: number | null
  net_tx?: number | null
  ping_ms?: number | null
  temp_c?: number | null
  battery?: number | null
  plugged?: boolean
  self_rss?: number | null
  self_cpu?: number | null
  disks?: Disk[]
}

export type Severity = 'info' | 'warning' | 'critical'

export interface MonitorEvent {
  id: number
  key: string
  kind: string
  severity: Severity
  title: string
  detail?: string
  metric?: string
  unit?: string
  started: number
  ended: number | null
  peak?: number | null
  seen?: number
  context?: {
    reading?: Record<string, number | null>
    top_cpu?: Array<{ pid: number; name: string; rss: number; cpu: number }>
    top_memory?: Array<{ pid: number; name: string; rss: number; cpu: number }>
  }
}

export interface MonitorNow {
  enabled: boolean
  running: boolean
  interval: number
  topbar: 'off' | 'numbers' | 'sparks' | 'dot'
  host: { name: string; os: string; cpus: number; threads: number; memory: number; boot: number }
  ts: number | null
  sample: Sample | null
  spark: Sample[]
  ping: { ok: boolean; ms: number | null; at: number; host: string } | null
  cost: { ms_per_sample: number; cpu_pct: number } | null
  open: MonitorEvent[]
  today: Partial<Record<Severity, number>>
  unseen: number
}

export interface Series {
  from: number
  to: number
  tier: number
  bucket: number
  points: number
  series: Record<string, Array<number | null>>
  gaps: Array<[number, number]>
  events: MonitorEvent[]
}

export const RANGES = ['15m', '1h', '6h', '24h', '7d', '30d', '90d', '1y'] as const
export type Range = (typeof RANGES)[number]

/** One hue per measure (tokens.css --m-*). */
export const HUE = {
  cpu: 'var(--m-cpu)', mem: 'var(--m-mem)', disk: 'var(--m-disk)', rx: 'var(--m-rx)',
  tx: 'var(--m-tx)', ping: 'var(--m-ping)', temp: 'var(--m-temp)',
  // Slightly Parallel's own memory: the product's colour among the machine's.
  self: 'var(--brand)',
} as const

export const SEVERITY_COLOR: Record<Severity, string> = {
  info: 'var(--text-tertiary)', warning: 'var(--status-amber)', critical: 'var(--status-red)',
}

export function useMonitorNow() {
  const visible = usePageVisible()
  const q = useQuery({
    queryKey: ['monitor', 'now'],
    queryFn: ({ signal }) => getJson<MonitorNow>('/api/monitor/now', signal),
    refetchInterval: (query) => {
      const d = query.state.data
      if (!visible) return false
      if (d && !d.enabled) return 30_000
      return Math.max(2, d?.interval ?? 5) * 1000
    },
    staleTime: 1000,
  })
  return q
}

export function useMonitorSeries(range: Range | { from: number; to: number }, live = true) {
  const visible = usePageVisible()
  const key = typeof range === 'string' ? range : `${Math.round(range.from)}-${Math.round(range.to)}`
  const url = typeof range === 'string' ? `/api/monitor/series?range=${range}` : `/api/monitor/series?from=${range.from}&to=${range.to}`
  const every = typeof range === 'string'
    ? ({ '15m': 5_000, '1h': 10_000, '6h': 30_000, '24h': 60_000 } as Record<string, number>)[range] ?? 300_000
    : 0
  return useQuery({
    queryKey: ['monitor', 'series', key],
    queryFn: ({ signal }) => getJson<Series>(url, signal),
    refetchInterval: live && visible && every ? every : false,
    placeholderData: (prev) => prev,
  })
}

export function useMonitorEvents(params: { days?: number; severity?: string; q?: string; limit?: number } = {}) {
  const qs = new URLSearchParams()
  if (params.days) qs.set('days', String(params.days))
  if (params.severity) qs.set('severity', params.severity)
  if (params.q) qs.set('q', params.q)
  qs.set('limit', String(params.limit ?? 300))
  return useQuery({
    queryKey: ['monitor', 'events', qs.toString()],
    queryFn: ({ signal }) => getJson<{ events: MonitorEvent[]; total: number; days?: Record<string, { n: number; worst: Severity }>; watched?: string[] }>(
      `/api/monitor/events?${qs}`, signal),
    refetchInterval: MONITOR_EVENTS_REFETCH_MS,
    placeholderData: (prev) => prev,
  })
}

export function useMonitorEvent(id: number | null) {
  return useQuery({
    queryKey: ['monitor', 'event', id],
    queryFn: ({ signal }) => getJson<{ event: MonitorEvent; processes: Array<{ ts: number; pid: number; name: string; label: string; rss: number; cpu: number }> }>(
      `/api/monitor/events/${id}`, signal),
    enabled: id != null,
  })
}

export function useMonitorProcesses(sort: 'rss' | 'cpu') {
  const visible = usePageVisible()
  return useQuery({
    queryKey: ['monitor', 'processes', sort],
    queryFn: ({ signal }) => getJson<{ at: number | null; count: number; processes: Array<{ pid: number; name: string; rss: number; cpu: number }>; programs: Array<{ name: string; rss: number; cpu: number; n: number }> }>(
      `/api/monitor/processes?sort=${sort}&limit=12`, signal),
    refetchInterval: visible ? 15_000 : false,
    placeholderData: (prev) => prev,
  })
}

export function useMonitorStorage() {
  return useQuery({
    queryKey: ['monitor', 'storage'],
    queryFn: ({ signal }) => getJson<{ file: string; bytes: number; tiers: Record<string, { rows: number; oldest: number }>; events: { rows: number; oldest: number | null } }>(
      '/api/monitor/storage', signal),
    refetchInterval: MONITOR_STORAGE_REFETCH_MS,
  })
}

/** The monitor.* settings, and a save that refreshes what depends on them. */
export function useMonitorSettings() {
  const values = useSettingsValues()
  const qc = useQueryClient()
  const save = useMutation({
    mutationFn: (v: Record<string, number | boolean | string>) => saveSettings(v),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: SETTINGS_QUERY_KEY })
      void qc.invalidateQueries({ queryKey: ['monitor'] })
    },
    onError: (e: Error) => toast.error(t('Could not save the monitor setting'), { description: e.message }),
  })
  return { values, save: save.mutate, saving: save.isPending, error: save.error as Error | null }
}

export function useSeenAll() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (id?: number) => postJson(id == null ? '/api/monitor/events/seen' : `/api/monitor/events/${id}/seen`, { actor: 'operator' }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['monitor'] }),
    onError: (e: Error) => toast.error(t('Could not mark the events as seen'), { description: e.message }),
  })
}

/* ------------------------------------------------------------------ words */

export { bytes, duration } from '../utils/format'
import { bytes } from '../utils/format'
import { t, locale } from '../i18n/scope/shell'


export const rate = (b: number | null | undefined) => (b == null ? '—' : `${bytes(b)}/s`)
export const pct = (v: number | null | undefined) => (v == null ? '—' : `${Math.round(v)}%`)
export const ms = (v: number | null | undefined) => (v == null ? '—' : `${Math.round(v)} ms`)


export function clock(ts: number, withDay = false): string {
  const d = new Date(ts * 1000)
  // 24-hour in both languages: en-GB, not en-US.
  const loc = locale()
  const hm = d.toLocaleTimeString(loc, { hour: '2-digit', minute: '2-digit' })
  if (!withDay) return hm
  const today = new Date()
  const same = d.toDateString() === today.toDateString()
  return same ? t('today {time}', { time: hm }) : `${dayMonth(d)} ${hm}`
}

/** Translate server-recorded monitor signal titles (sysmon_detect.py / sysmon.py). */
export function eventTitle(e: Pick<MonitorEvent, 'title'> & { key?: string }): string {
  const key = e.key ?? ''
  const title = e.title ?? ''
  if (key === 'cpu.high' || title === 'CPU busy') return t('CPU busy')
  if (key === 'mem.high' || title === 'Memory almost full') return t('Memory almost full')
  if (key === 'swap.growing' || title === 'Swapping to disk') return t('Swapping to disk')
  if (key === 'temp.high' || title === 'Running hot') return t('Running hot')
  if (key === 'battery.low' || title === 'Battery low') return t('Battery low')
  if (key === 'net.slow' || title === 'Slow connection') return t('Slow connection')
  if (key === 'net.down' || title === 'No connection') return t('No connection')
  if (key === 'system.boot' || title === 'Computer restarted') return t('Computer restarted')
  if (key === 'monitor.gap' || title === 'No readings') return t('No readings')
  if (key === 'unusual.cpu' || title === 'Unusual CPU') return t('Unusual CPU')
  if (key === 'unusual.net_rx' || title === 'Unusual download') return t('Unusual download')
  if (key === 'unusual.net_tx' || title === 'Unusual upload') return t('Unusual upload')
  if (key === 'unusual.disk_read' || title === 'Unusual disk reads') return t('Unusual disk reads')
  if (key === 'unusual.disk_write' || title === 'Unusual disk writes') return t('Unusual disk writes')
  const lowMatch = key.startsWith('disk.low:') ? key.slice('disk.low:'.length) : /^Disk (.+) almost full$/.exec(title)?.[1]
  if (lowMatch) return t('Disk {mount} almost full', { mount: lowMatch })
  const fillMatch = key.startsWith('disk.filling:') ? key.slice('disk.filling:'.length) : /^Disk (.+) filling up$/.exec(title)?.[1]
  if (fillMatch) return t('Disk {mount} filling up', { mount: fillMatch })
  if (key.startsWith('leak:') || title.startsWith('Possible memory leak: ')) {
    const label = title.startsWith('Possible memory leak: ')
      ? title.slice('Possible memory leak: '.length)
      : key.slice('leak:'.length).split(':')[0] || key.slice('leak:'.length)
    return t('Possible memory leak: {label}', { label })
  }
  return title
}

/** The worst thing going on now, as the health word the page leads with. */
export function health(now: MonitorNow | undefined): { word: string; tone: Severity | 'ok' | 'off' } {
  if (!now) return { word: t('Reading…'), tone: 'info' }
  if (!now.enabled) return { word: t('Monitor off'), tone: 'off' }
  const worst = now.open.find((e) => e.severity === 'critical') ?? now.open.find((e) => e.severity === 'warning')
  if (worst) return { word: eventTitle(worst), tone: worst.severity }
  return { word: t('All normal'), tone: 'ok' }
}
