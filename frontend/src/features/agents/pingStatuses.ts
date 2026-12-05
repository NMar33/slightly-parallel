import { useQuery } from '@tanstack/react-query'

import { getJson } from '../../lib/getJson'

type PingState = 'eligible' | 'scheduled' | 'quiet_hours' | 'waiting_idle' | 'waiting_input' | 'unavailable' | 'unknown'
type DraftWait = { state: 'waiting_draft'; next_at: null; terminal_id: string; waiting_since: string }
export type Status = ({ state: PingState; next_at: string | null } | DraftWait) & { enrollment?: 'unknown' }

const POLL_INTERVAL_MS = 30_000

export type PingStatuses = Record<string, Status>

export function usePingStatuses() {
  return useQuery({
    queryKey: ['agents', 'ping-status'],
    queryFn: ({ signal }) => getJson<Record<string, Status>>('/api/agents/ping-status', signal),
    staleTime: POLL_INTERVAL_MS,
    refetchInterval: POLL_INTERVAL_MS,
  })
}
