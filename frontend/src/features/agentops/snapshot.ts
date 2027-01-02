import { registryData, type Scan } from './registryData'
import type { LaunchItem } from './commands'
import { graphData, groupBy, rowsByType, type AssignmentView } from './graphData'
import { useQuery, type QueryFunctionContext } from '@tanstack/react-query'
import { answered, postJson } from '../../lib/getJson'
import { useSettingsValues } from '../../lib/settings'
import { readPolicy } from './contextFacts'
import { helperRecords } from './helperRecords'
import { nextStep, reasonText, type Advised, type Reasoned } from './reasons'
import type { HubView, Job, Member, Overview, TeamFacts, ProjectView, ProjectSettings, ModelChoice, ModeEnabled, Values } from './view'
import { WORKSPACE_KINDS } from './view'

interface Block extends Reasoned, Advised { reason: string }
interface TerminalSession {
  session_id: string
  agent_id: string | null
  cli: string
  model?: string | null
  cwd?: string | null
  working_project?: string | null
  last_write_project?: string | null
  last_write_at?: string | null
  last_write_source?: string | null
  affected_teams?: { team_id: string; name: string; project: string }[] | null
}

interface Snapshot {
  cursor?: number
  version: number
  project: string
  team_mode: boolean
  registry?: boolean
  clis?: string[]
  scan?: Scan
  mode_enabled?: ModeEnabled | null
  objects: Record<string, unknown>[]
  agents: (TeamFacts & { agent_id: string; name?: string | null; session_ref: string })[]
  sessions: TerminalSession[]
  actions: Record<string, { allowed: string[]; blocked: Record<string, Block> }>
  states: Record<string, { status: string; source: string; at: string }>
}

const word = (value: unknown) => typeof value === 'string' ? value : undefined

/** Read the authorized snapshot only. Never fill missing identities from the global roster. */
export function projectView(data: Snapshot): ProjectView {
  const { project, objects, actions, clis = [] } = data
  const rows = rowsByType(objects)
  const settings: ProjectSettings = rows('ProjectSettings').find(o => o.project === project) ?? {}
  const registry = data.registry === true ? registryData(rows, project, data.agents, data.scan) : undefined
  const permission = (id: string, action: string) => ({
    allowed: !!actions[id]?.allowed.includes(action) && !actions[id]?.blocked[action], reason: blocked(id, action),
  })
  if (data.team_mode !== true) return { project, enabled: false, settings, clis, registry, permission, graph: graphData([]),
    teams: [], pending: [], agents: [], roles: [] }
  const helpers = helperRecords(rows, project)
  const byId = new Map(objects.map(row => [row.id, row]))
  const agentsById = groupBy(data.agents, a => a.agent_id)
  const sessionsByAgent = groupBy(data.sessions, s => s.agent_id)
  const rolesByAgent = groupBy(rows('AgentRole'), r => r.agent_id)
  const templates = groupBy(rows('Role'), r => r.id)
  const seatsByHub = groupBy(rows('Participation'), p => p.hub_id)
  const assignmentsBySeat = groupBy(rows('Assignment'), a => a.participation_id)
  const hubsByTeam = groupBy(rows('Hub'), h => h.team_id)
  const itemsByHub = groupBy(rows('Item'), i => i.hub_id)
  const itemsByLaunch = groupBy(rows('Item'), i => i.launch_id)
  const grantsByAgent = groupBy(rows('Grant'), g => g.agent_id)
  const worksById = groupBy(rows('Work'), w => w.id)
  const roleOf = (agent: string, session: string) => rolesByAgent.get(agent)?.find(r => r.session_ref === session)
  function blocked(id: string, action = 'open_terminal') {
    const block = actions[id]?.blocked[action]
    if (block) return [reasonText(block), nextStep(block)].filter(Boolean).join(' · ')
  }

  const active: AssignmentView[] = []
  function members(hub: string): Member[] {
    return (seatsByHub.get(hub) ?? []).flatMap(p => {
      if (p.left_at) return []
      const agent = agentsById.get(String(p.agent_id))?.[0]
      if (!agent || (p.session_ref && p.session_ref !== agent.session_ref)) return []
      const id = agent.agent_id
      const role = roleOf(id, agent.session_ref)
      const template = templates.get(role?.role_id)?.find(r => r.version === role?.role_version)
      const session = sessionsByAgent.get(id)?.[0]
      const place = byId.get(p.workspace_id)
      const workspace = place?.type === 'Workspace' && (!place.project || place.project === project) ? place : undefined
      const kind = WORKSPACE_KINDS.find(k => k === workspace?.workspace_type)
      const assignments = (assignmentsBySeat.get(p.id) ?? []).filter(a => a.status !== 'cancelled' && a.status !== 'completed')
      const jobs: Job[] = []
      const work = assignments.flatMap(a => {
        const job = byId.get(a.work_id)
        if (!job || job.type !== 'Work' || job.project !== project) return []
        if (job.status === 'open') active.push({
          id: String(a.id), from: hub, work: String(job.id), goal: String(job.goal),
          version: Number(job.version), revision: job.revision,
          hasWorkspace: Boolean(workspace?.id), repository: word(workspace?.repository),
        })
        jobs.push({ id: String(a.id), version: Number(a.version), goal: String(job.goal), status: String(a.status),
          goAt: word(a.go_at), startedAt: word(a.started_at), untaken: a.untaken === true })
        return [word(job.goal)]
      }).filter(Boolean).join(' · ')
      const overview = p.overview as Overview | undefined
      const waiting: NonNullable<Overview['waiting']> = overview?.waiting ?? assignments.filter(a => a.status === 'waiting')
        .map(a => ({ value: a.waiting_for as { kind: string; id: string } | null, reason: reasonText(a), source: 'agent' }))
      const waits = waiting.map(({ value: address, reason, at, source }) => {
        const name = address?.kind === 'agent' ? agentsById.get(address.id ?? '')?.[0]?.name
          : address?.id && word(byId.get(address.id)?.name)
        return { reason: reason ?? undefined, target: name || address?.id || undefined, hidden: !!address && !address.id,
          since: at ?? undefined, source }
      })
      return [{
        helpers: helpers(p, role?.effective as Values | undefined),
        seat: { id: String(p.id), version: Number(p.version), workspaceVersion: workspace && Number(workspace.version) },
        id, name: agent.name || id, replacement: agent.replacement, availability: word(p.availability),
        busy: typeof p.busy === 'number' ? p.busy : undefined, capacity: Number(p.capacity) || undefined, role: word(role?.role_name) ?? word(template?.name), cli: session?.cli, model: session?.model ?? undefined,
        workspaceId: word(workspace?.id),
        workspaceKind: word(workspace?.directory) ? kind : undefined,
        workspace: word(workspace?.directory) || word(session?.cwd), branch: word(workspace?.ref), work, jobs, state: data.states[id],
        terminal: !blocked(id) && actions[id]?.allowed.includes('open_terminal') ? session?.session_id : undefined,
        overview, waits, wait: waits[0]?.reason,
        reason: blocked(id),
      }]
    })
  }

  function hubs(team: string): HubView[] {
    return (hubsByTeam.get(team) ?? []).map(h => {
      const id = String(h.id)
      const failures = (itemsByHub.get(id) ?? []).filter(i => i.stage === 'failed' && !i.later_ready).map(i => ({
        id: String(i.id), name: String(i.name), reason: blocked(String(i.id)) || [reasonText(i), nextStep(i)].filter(Boolean).join(' · ') || word(i.error) || word(i.failure) || '—',
      }))
      return {
        id, name: String(h.name), purpose: String(h.purpose), inbound: Array.isArray(h.inbound) ? h.inbound.map(String) : [], manager: word(h.manager_id),
        argv: Array.isArray(h.argv) ? h.argv.map(String) : undefined,
        vacant: Array.isArray(h.vacant_seats) ? h.vacant_seats : [],
        members: members(id), blocked: blocked(id), failures,
      }
    })
  }

  const launchesByTeam = groupBy(rows('Launch').filter(l => l.project === project), l => l.team_id)
  const launches = (team: unknown) => (launchesByTeam.get(team) ?? [])
    .map(l => ({ id: String(l.id), items: (itemsByLaunch.get(l.id) ?? []).map(i => ({
      ...i, assignment: word(byId.get(i.assignment_id)?.status), untaken: byId.get(i.assignment_id)?.untaken === true,
    } as unknown as LaunchItem)) })).filter(l => l.items.length)
  const teams = rows('Team').filter(team => Array.isArray(team.projects) && team.projects.includes(project))
    .map(team => ({ id: String(team.id), projects: (team.projects as unknown[]).map(String), version: Number(team.version), status: word(team.status), name: String(team.name), launches: launches(team.id), defaults: (team.model_defaults ?? {}) as ModelChoice, context: readPolicy(team.context_policy), hubs: hubs(String(team.id)) }))
  const roles = rows('Role').map(r => ({ id: String(r.id), name: String(r.name),
    builtin: r.builtin === true, fields: (r.fields ?? {}) as Values, version: Number(r.version) }))
  const agents = data.agents.map(a => {
    const role = roleOf(a.agent_id, a.session_ref)
    return {
      id: a.agent_id, name: a.name || a.agent_id, sessionRef: a.session_ref,
      grants: (grantsByAgent.get(a.agent_id) ?? []).filter(g => g.session_ref === a.session_ref && !g.revoked_at)
        .map(g => ({ id: String(g.id), version: Number(g.version), parent: word(g.parent_id), issuer: word(g.issuer), scope: (g.scope ?? undefined) as Values | undefined,
          actions: Array.isArray(g.actions) ? g.actions.map(String) : [], expires: word(g.expires_at) })),
      effective: (role?.effective ?? {}) as Values, sources: (role?.sources ?? {}) as Values,
      overrides: (role?.overrides ?? {}) as Values, templateVersion: role ? Number(role.role_version) : undefined,
      roleName: word(role?.role_name), role: word(role?.role_id), roleVersion: role ? Number(role.version) : undefined,
      terminal: sessionsByAgent.get(a.agent_id)?.[0]?.session_id,
    }
  })
  const pending = objects.filter(o => (o.type === 'Item' && !['ready', 'failed'].includes(String(o.stage)))
    || (o.type === 'Request' && !['completed', 'cancelled', 'replaced'].includes(String(o.status))))
    .map(o => ({ id: String(o.id), status: String(o.stage ?? o.status),
      name: String(o.name ?? worksById.get(o.work_id)?.[0]?.goal ?? o.id) }))
  return { project, cursor: data.cursor, enabled: true, settings, clis, registry, modeEnabled: data.mode_enabled, permission, graph: graphData(objects, active), pending, teams, roles, agents }
}

export const MODE = 'agents.multi_agent_development'
const REFRESH_MS = 5000

/** The server answers 304 while nothing changed: the view already read is then returned as it is, by reference. */
export function projectQuery(project: string, overview = false) {
  const queryKey = ['agentops', project, ...(overview ? ['overview'] : [])]
  return {
    queryKey,
    retry: false,
    queryFn: async ({ signal, client }: QueryFunctionContext): Promise<ProjectView> => {
      const known = client.getQueryData<ProjectView>(queryKey)
      const res = await answered('/api/agentops/ops_read', signal,
        known?.etag ? { 'if-none-match': known.etag } : undefined, { project, ...(overview && { overview }) })
      if (res.status === 304 && known) return known
      const data = await res.json() as Snapshot
      if (data.project !== project) throw new Error('Project mismatch')
      return { ...projectView(data), etag: res.headers.get('etag') ?? undefined }
    },
    refetchInterval: REFRESH_MS,
  }
}

export function terminalKey(project: string, sid: string, agentId: string, field: 'terminal_id' | 'finish_terminal_id') {
  return [...projectQuery(project).queryKey, field, sid, agentId]
}

export function useTerminalFacts(project: string, sid: string, agentId: string,
  field: 'terminal_id' | 'finish_terminal_id', enabled = true) {
  return useQuery({
    queryKey: terminalKey(project, sid, agentId, field),
    staleTime: 0, refetchOnWindowFocus: true,
    enabled: enabled && !!project && !!sid && !!agentId,
    retry: false, gcTime: 0,
    queryFn: async ({ signal }) => {
      const data = await postJson<Snapshot>('/api/agentops/ops_read', { project, [field]: sid }, signal)
      const session = data.project === project && data.sessions?.find(s => s.session_id === sid && s.agent_id === agentId)
      if (!session) throw new Error('Terminal mismatch')
      return session
    },
  })
}

/** `overview` asks for the coordinator's facts in the same read, never in a second one. */
export function useProjectView(project: string, settingsOpen = false, overview = false) {
  const mode = useSettingsValues()?.[MODE]
  const query = useQuery({ ...projectQuery(project, overview), enabled: (mode === true || settingsOpen) && !!project,
    // Keep the graph on screen while the read with the other set of facts arrives.
    placeholderData: (previous?: ProjectView) => previous?.project === project ? previous : undefined })
  return { mode, view: (mode === true || settingsOpen) && query.isSuccess ? query.data : null, error: query.error }
}
