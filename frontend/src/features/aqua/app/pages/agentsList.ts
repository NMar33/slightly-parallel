/**
 * The «Agents» page's list: the project's chats as rows, then
 * filtered, sorted and grouped. Pure; tested in pages.test.tsx.
 */

import type { TeamFacts } from '../../../agentops/view'
import { agentToolLabelOf, agentToolSlugOf, toolLabelOf } from '../../../../utils/agentLabel'
import { isAsleep, type AquaSession } from '../model'
import { AGENT_NAME } from '../tabs/Plus'
import { activity, lastStop, type Activity } from './activity'
import type { ResumeCmd } from './batch'

/** One chat, as GET /api/terminal/project-agents gives it. */
export interface ProjectAgent extends TeamFacts {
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
  state?: AquaSession['state']
  starting?: boolean
  stall?: AquaSession['stall']
  error?: { text: string; at: number }
  permission?: { text: string; at: number; kind?: 'permission' | 'action' }
  survey?: boolean
}

export function liveFromSession(s: AquaSession, title: string): Live {
  return {
    sid: s.id,
    title,
    asleep: isAsleep(s),
    state: s.state,
    starting: s.starting,
    stall: s.stall,
    error: s.agent_error,
    permission: s.agent_permission,
    survey: s.startup_question === 'survey',
  }
}

export interface AgentRow extends ProjectAgent {
  /** The agent program, or null for a tool the window does not know. */
  cmd: ResumeCmd | null
  toolName: string
  live: Live | null
  /** Running: a live tab holds it and it is not asleep. */
  running: boolean
  act: Activity
}

export type SortBy = 'index' | 'last' | 'name'
export type GroupBy = 'tool' | 'none'
export type Show = 'all' | 'running' | 'stopped'

const RESUME_CMD: Record<string, ResumeCmd> = {
  'claude-code': 'claude',
  claude: 'claude',
  codex: 'codex',
  opencode: 'opencode',
  antigravity: 'agy',
  agy: 'agy',
}

export function rowsOf(agents: ProjectAgent[], liveOf: (agentId: string) => Live | null, now: number): AgentRow[] {
  const stop = lastStop(agents.flatMap((a) => a.times), now)
  return agents.map((a) => {
    const tool = a.tool || agentToolSlugOf(a.agent_id)
    const cmd = RESUME_CMD[tool] ?? null
    const live = liveOf(a.agent_id)
    return {
      ...a, tool, cmd, toolName: toolLabelOf(tool) || agentToolLabelOf(a.agent_id) || a.tool || '—', live,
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
  const order = [...Object.values(AGENT_NAME), toolLabelOf('antigravity')]
  const groups = new Map<string, AgentRow[]>()
  for (const r of sorted) groups.set(r.toolName, [...(groups.get(r.toolName) ?? []), r])
  const rank = (k: string) => { const i = order.indexOf(k); return i < 0 ? order.length : i }
  return [...groups.entries()].sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .map(([k, rs]) => ({ key: k, title: k, rows: rs }))
}
