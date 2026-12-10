/**
 * The «Agents» page's list (tk_9eaeace2): the project's chats as rows, then
 * filtered, sorted and grouped. Pure; tested in pages.test.tsx.
 */

import { AGENT_NAME, agentOf, type AgentCmd } from '../tabs/Plus'
import { activity, lastStop, type Activity } from './activity'

/** One chat, as GET /api/terminal/project-agents gives it. */
export interface ProjectAgent {
  agent_id: string
  name: string
  tool: string
  resumable: boolean
  /** Epoch seconds; null when never stamped. */
  last_active: number | null
  turns_7d: number
  /** The operator's turns of the last two weeks, epoch seconds, oldest first. */
  times: number[]
}

/** The tab a chat runs in now, from the window's own live terminal list. */
export interface Live {
  sid: string
  title: string
  asleep: boolean
  error?: { text: string; at: number }
  permission?: { text: string; at: number; kind?: 'permission' | 'action' }
  survey?: boolean
}

export interface AgentRow extends ProjectAgent {
  /** The agent program, or null for a tool the window does not know. */
  cmd: AgentCmd | null
  toolName: string
  live: Live | null
  /** Running: a live tab holds it and it is not asleep. */
  running: boolean
  act: Activity
}

export type SortBy = 'index' | 'last' | 'name'
export type GroupBy = 'tool' | 'none'
export type Show = 'all' | 'running' | 'stopped'

const KNOWN = new Set(['claude-code', 'claude', 'codex', 'opencode'])

export function rowsOf(agents: ProjectAgent[], liveOf: (agentId: string) => Live | null, now: number): AgentRow[] {
  const stop = lastStop(agents.flatMap((a) => a.times), now)
  return agents.map((a) => {
    const cmd = KNOWN.has(a.tool) ? agentOf(a.tool, undefined, undefined, 'claude') : null
    const live = liveOf(a.agent_id)
    return {
      ...a, cmd, toolName: cmd ? AGENT_NAME[cmd] : a.tool || '—', live,
      running: !!live && !live.asleep, act: activity(a.times, stop, now),
    }
  })
}

const label = (r: AgentRow) => (r.name || r.agent_id).toLowerCase()

export function arrange(rows: AgentRow[], o: { sort: SortBy; group: GroupBy; show: Show; query: string }): Array<{ key: string; title: string; rows: AgentRow[] }> {
  const q = o.query.trim().toLowerCase()
  const kept = rows.filter((r) =>
    (o.show === 'all' || (o.show === 'running') === r.running)
    && (!q || r.name.toLowerCase().includes(q) || r.agent_id.toLowerCase().includes(q)))
  const recent = (a: AgentRow, b: AgentRow) => (b.last_active ?? 0) - (a.last_active ?? 0)
  const by: Record<SortBy, (a: AgentRow, b: AgentRow) => number> = {
    index: (a, b) => b.act.score - a.act.score || recent(a, b) || a.agent_id.localeCompare(b.agent_id),
    last: (a, b) => recent(a, b) || a.agent_id.localeCompare(b.agent_id),
    name: (a, b) => label(a).localeCompare(label(b)) || a.agent_id.localeCompare(b.agent_id),
  }
  const sorted = [...kept].sort(by[o.sort])
  if (o.group === 'none') return sorted.length ? [{ key: '', title: '', rows: sorted }] : []
  const order = [...Object.values(AGENT_NAME)]
  const groups = new Map<string, AgentRow[]>()
  for (const r of sorted) groups.set(r.toolName, [...(groups.get(r.toolName) ?? []), r])
  const rank = (k: string) => { const i = order.indexOf(k); return i < 0 ? order.length : i }
  return [...groups.entries()].sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .map(([k, rs]) => ({ key: k, title: k, rows: rs }))
}
