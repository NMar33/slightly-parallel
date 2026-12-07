import { useSyncExternalStore } from 'react'
import { getJson } from '../../../lib/getJson'
import { findIds } from '../../terminal/messageMenu/ids'
import { readActionSessions } from './api'
import { openNativeAgentTerminal } from './bridge'
import { isAsleep, roleOf, type AquaSession } from './model'
import type { TabInfo } from './tabs/facts'

declare global {
  interface Window {
    __spDashboardAgentMenus?: boolean
  }
}

const nativeDashboard = () => typeof window !== 'undefined' && window.__spDashboardAgentMenus === true
const subscribe = (changed: () => void) => {
  window.addEventListener('sp-dashboard-agent-menus', changed)
  return () => window.removeEventListener('sp-dashboard-agent-menus', changed)
}

export const useDashboardAgentMenus = () => useSyncExternalStore(subscribe, nativeDashboard, () => false)
export const isAgentMention = (id: string) => findIds(id).some((match) => match.kind === 'agent' && match.id === id)

export function requestAgentTerminal(agent: string, tab?: string): boolean {
  if (!isAgentMention(agent)) return false
  if (openNativeAgentTerminal(agent, tab)) return true
  if (!nativeDashboard()) return false
  // Electron intercepts this request from the isolated dashboard before loading it.
  const suffix = tab ? `/${encodeURIComponent(tab)}` : ''
  window.location.assign(`/_sp/terminal-agent/${encodeURIComponent(agent)}${suffix}`)
  return true
}

const recent = (s: AquaSession) => Math.max(
  (s.last_output || 0) * 1000,
  Date.parse(s.woken_at || s.created) || 0,
)

export function agentTerminals(agent: string, sessions: AquaSession[], tabs: Record<string, TabInfo> | null) {
  return sessions.filter((s) => {
    if (roleOf(s) === 'server') return false
    const linked = tabs?.[s.id]?.agent_id
    if (linked && s.agent_id && linked !== s.agent_id) return false
    return (s.state !== 'ended' || isAsleep(s)) && (linked || s.agent_id) === agent
  }).sort((a, b) => recent(b) - recent(a) || (b.created || '').localeCompare(a.created || '') || b.id.localeCompare(a.id))
}

/** `command`: what the terminal will run (servers before tk_9eaeace2's batch resume do not send it). */
export interface AgentResumePreview { cwd: string; command?: string; resume_revision: string }
export const readAgentResume = (agent: string) =>
  getJson<AgentResumePreview>(`/api/terminal/resume/${encodeURIComponent(agent)}`)

/** Resolve again when an operation crosses into the terminal window. */
export async function readAgentTerminals(agent: string) {
  return agentTerminals(agent, await readActionSessions(), null)
}
