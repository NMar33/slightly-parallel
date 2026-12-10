/**
 * What each terminal tab costs (GET /api/terminal/usage): its process
 * tree's memory now and its CPU from the system monitor's last scan, read
 * every USAGE_POLL_MS while the resources panel shows them, and how the
 * panel orders them.
 */

import { useQuery } from '@tanstack/react-query'

import { getJson } from '../../../../lib/getJson'

export interface UsageRow {
  id: string
  label: string
  project: string
  agent_id: string
  role: string
  state: string
  /** The tree's RSS now; null when no process of it could be read. */
  memory_bytes: number | null
  /** The tree's share of the whole machine at the monitor's last scan; null without a monitor. */
  cpu_pct: number | null
  procs_n: number
}

export interface Usage {
  sessions: UsageRow[]
  /** Unix seconds: when the memory was read, and the monitor's scan the CPU comes from (null without CPU). */
  measured_at: number
  cpu_measured_at: number | null
  /** Slightly Parallel's own server, from the monitor's last sample; null without a monitor. */
  server: { self_rss: number | null; self_cpu: number | null; measured_at: number } | null
}

/** The resources panel's cadence, as the Monitor's hour of charts: the CPU under it changes every 30 s at most. */
export const USAGE_POLL_MS = 10_000

/** The tabs' usage, while a panel shows it; the poll pauses with the page hidden (React Query's interval stays in the foreground). */
export function useTerminalUsage() {
  return useQuery({
    queryKey: ['terminal', 'usage'],
    queryFn: ({ signal }) => getJson<Usage>('/api/terminal/usage', signal),
    refetchInterval: USAGE_POLL_MS,
    retry: false,
  })
}

export type UsageSort = { by: 'label' | 'project' | 'memory' | 'cpu'; descending: boolean }

/** The heaviest first by memory, until a heading says otherwise. */
export const FIRST_SORT: UsageSort = { by: 'memory', descending: true }

const NUMBERS: ReadonlySet<UsageSort['by']> = new Set(['memory', 'cpu'])

/** A heading clicked: the same one turns the order round; another starts heaviest first for a number, A to Z for a name (as the limit panel's table). */
export const nextSort = (sort: UsageSort, by: UsageSort['by']): UsageSort =>
  sort.by === by ? { by, descending: !sort.descending } : { by, descending: NUMBERS.has(by) }

/** The rows in `sort`'s order; a row with no number goes last either way, ties keep the server's order. */
export function sortUsage(rows: readonly UsageRow[], sort: UsageSort): UsageRow[] {
  const sign = sort.descending ? -1 : 1
  const compare = (a: UsageRow, b: UsageRow): number => {
    if (sort.by === 'label' || sort.by === 'project') return sign * a[sort.by].localeCompare(b[sort.by])
    const x = sort.by === 'memory' ? a.memory_bytes : a.cpu_pct
    const y = sort.by === 'memory' ? b.memory_bytes : b.cpu_pct
    if (x == null || y == null) return x == null && y == null ? 0 : x == null ? 1 : -1
    return sign * (x - y)
  }
  return rows.map((row, at) => ({ row, at })).sort((a, b) => compare(a.row, b.row) || a.at - b.at).map(({ row }) => row)
}
