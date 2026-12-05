import { createContext, useContext } from 'react'
import { Radio } from 'lucide-react'
import { t } from '../../../i18n/scope/aqua'
import { roleOf, type AquaSession } from './model'
import type { TabInfo } from './tabs/facts'
import type { PingStatuses } from '../../agents/pingStatuses'

export const PingAgents = createContext<ReadonlyMap<string, string>>(new Map())

export function enrolledTabs(sessions: AquaSession[], tabs: Record<string, TabInfo> | null, statuses?: PingStatuses) {
  const enrolled = new Map<string, string>()
  if (!statuses) return enrolled
  for (const s of sessions) {
    if (roleOf(s) === 'server') continue
    const linked = tabs?.[s.id]?.agent_id
    if (linked && s.agent_id && linked !== s.agent_id) continue
    const agent = linked || s.agent_id
    if (agent && statuses[agent] && statuses[agent].enrollment !== 'unknown') enrolled.set(s.id, agent)
  }
  return enrolled
}

export function usePingDescription(session: AquaSession) {
  return useContext(PingAgents).has(session.id) ? t('Keep-alive enabled') : undefined
}

export function PingMark({ sessions, count = false }: { sessions: AquaSession[]; count?: boolean }) {
  const enrolled = useContext(PingAgents)
  const total = new Set(sessions.map(s => enrolled.get(s.id)).filter(Boolean)).size
  if (!total) return null
  const label = count ? t('Chats with keep-alive: {n}', { n: total }) : t('Keep-alive enabled')
  return <span role="img" aria-label={label} title={label} className="inline-flex shrink-0 items-center gap-2 text-10 aq-ink2">
    <Radio size={12} aria-hidden />{count && total}
  </span>
}
