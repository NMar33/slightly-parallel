import { useQuery } from '@tanstack/react-query'
import { postJson } from '../../lib/getJson'
import { useSettingsValues } from '../../lib/settings'
import type { HubView, Member, ProjectView } from './view'

interface Block { reason: string; next_step?: string | null }
interface Snapshot {
  version: number
  project: string
  team_mode: boolean
  objects: Record<string, unknown>[]
  agents: { agent_id: string; name?: string | null; session_ref: string }[]
  sessions: { session_id: string; agent_id: string | null; cli: string; model?: string | null }[]
  actions: Record<string, { allowed: string[]; blocked: Record<string, Block> }>
  states: Record<string, { status: string; source: string; at: string }>
}

const word = (value: unknown) => typeof value === 'string' ? value : undefined

/** Read the authorized snapshot only. Never fill missing identities from the global roster. */
export function projectView(data: Snapshot): ProjectView {
  const { project, objects, actions } = data
  if (data.team_mode !== true) return { project, enabled: false, teams: [], pending: [], agents: [], roles: [], permission: () => ({ allowed: false }) }
  const rows = (kind: string) => objects.filter(row => row.type === kind)
  const byId = new Map(objects.map(row => [row.id, row]))
  function blocked(id: string, action = 'open_terminal') {
    const block = actions[id]?.blocked[action]
    if (block) return [block.reason, block.next_step].filter(Boolean).join(' · ')
  }

  function members(hub: string): Member[] {
    return rows('Participation').flatMap(p => {
      if (p.hub_id !== hub || p.left_at) return []
      const agent = data.agents.find(a => a.agent_id === p.agent_id)
      if (!agent || (p.session_ref && p.session_ref !== agent.session_ref)) return []
      const id = agent.agent_id
      const role = rows('AgentRole').find(r => r.agent_id === id && r.session_ref === agent.session_ref)
      const template = rows('Role').find(r => r.id === role?.role_id && r.version === role?.role_version)
      const session = data.sessions.find(s => s.agent_id === id)
      const workspace = byId.get(p.workspace_id)
      const assignments = rows('Assignment').filter(a => a.participation_id === p.id && a.status !== 'cancelled' && a.status !== 'completed')
      const work = assignments.map(a => word(byId.get(a.work_id)?.goal)).filter(Boolean).join(' · ')
      return [{
        id, name: agent.name || id, role: word(template?.name), cli: session?.cli, model: session?.model ?? undefined,
        workspace: word(workspace?.directory), branch: word(workspace?.ref), work, state: data.states[id],
        terminal: !blocked(id) && actions[id]?.allowed.includes('open_terminal') ? session?.session_id : undefined,
        wait: word(assignments.find(a => a.status === 'waiting')?.reason),
        reason: blocked(id),
      }]
    })
  }

  function hubs(team: string): HubView[] {
    return rows('Hub').filter(h => h.team_id === team).map(h => {
      const id = String(h.id)
      const failures = rows('Item').filter(i => i.hub_id === id && i.stage === 'failed').map(i => ({
        id: String(i.id), name: String(i.name), reason: blocked(String(i.id)) || word(i.reason) || word(i.error) || word(i.failure) || '—',
      }))
      return {
        id, name: String(h.name), purpose: String(h.purpose), manager: word(h.manager_id),
        members: members(id), blocked: blocked(id), failures,
      }
    })
  }

  const teams = rows('Team').filter(team => Array.isArray(team.projects) && team.projects.includes(project))
    .map(team => ({ id: String(team.id), version: Number(team.version), name: String(team.name), hubs: hubs(String(team.id)) }))
  const roles = rows('Role').map(r => ({ id: String(r.id), name: String(r.name) }))
  const agents = data.agents.map(a => {
    const role = rows('AgentRole').find(r => r.agent_id === a.agent_id && r.session_ref === a.session_ref)
    return {
      id: a.agent_id, name: a.name || a.agent_id, sessionRef: a.session_ref,
      grants: rows('Grant').filter(g => g.agent_id === a.agent_id && g.session_ref === a.session_ref && !g.revoked_at)
        .map(g => ({ id: String(g.id), actions: Array.isArray(g.actions) ? g.actions.map(String) : [], expires: word(g.expires_at) })),
      role: word(role?.role_id), roleVersion: role ? Number(role.version) : undefined,
      terminal: data.sessions.find(s => s.agent_id === a.agent_id)?.session_id,
    }
  })
  const pending = objects.filter(o => (o.type === 'Item' && !['ready', 'failed'].includes(String(o.stage)))
    || (o.type === 'Request' && !['completed', 'cancelled', 'replaced'].includes(String(o.status))))
    .map(o => ({ id: String(o.id), label: [o.name ?? o.id, o.stage ?? o.status].join(' · ') }))
  return { project, enabled: true, pending, teams, roles, agents, permission: (id, action) => ({
    allowed: !!actions[id]?.allowed.includes(action) && !actions[id]?.blocked[action], reason: blocked(id, action),
  }) }
}

export const MODE = 'agents.multi_agent_development'
const REFRESH_MS = 5000

export function projectQuery(project: string) {
  return {
    queryKey: ['agentops', project],
    retry: false,
    queryFn: async ({ signal }: { signal: AbortSignal }) => {
      const data = await postJson<Snapshot>('/api/agentops/ops_read', { project }, signal)
      if (data.project !== project) throw new Error('Project mismatch')
      return projectView(data)
    },
    refetchInterval: REFRESH_MS,
  }
}

export function useProjectView(project: string) {
  const mode = useSettingsValues()?.[MODE]
  const query = useQuery({ ...projectQuery(project), enabled: mode === true && !!project })
  return { mode, view: mode === true && query.isSuccess ? query.data : null, error: query.error }
}
