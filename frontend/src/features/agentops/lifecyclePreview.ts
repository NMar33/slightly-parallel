import type { Edit, Result } from './commands'
import type { HubView, Member, ProjectView, Seat, TeamView } from './view'
import type { WorkspaceCheck } from './WorkspaceState'

export type Target = { hub: HubView; seat: Seat; member?: Member }
export type Transition = 'pause' | 'resume' | 'archive'

export function targets(team: TeamView): Target[] {
  return team.hubs.flatMap(hub => [
    ...hub.members.flatMap(member => member.seat ? [{ hub, seat: member.seat, member }] : []),
    ...(hub.vacant ?? []).map(seat => ({ hub, seat })),
  ])
}

export function permission(view: ProjectView, team: TeamView, action: Transition | 'replace', target?: Target) {
  const access = view.permission(team.id, action)
  return access.allowed && target ? view.permission(target.hub.id, action) : access
}

interface Impact extends Result {
  status?: string
  to?: string
  previous?: string
  projects?: string[]
  assignments: string[]
  requests: string[]
  request_count?: number
  ended?: string[]
  separate_copy?: boolean
  /** Whether the previous agent's program has ended. null: it cannot be known. */
  session_stopped?: boolean | null
  stop_reason?: string
  stop_reason_code?: string
  /** The workspace changes hands and has a recorded writer. */
  stop_required?: boolean
  next_step?: string
  next_step_code?: string
  resource_notice?: string
  resource_notice_code?: string
  workspace?: { id: string; writer?: string; owned: string[]; shared: string[] } | null
  workspace_check?: WorkspaceCheck
  awaiting_acceptance?: boolean
  /** The seat whose terminal can be closed from here, while its agent is not proven to have stopped. */
  stop_agent?: { participation_id: string; version: number } | null
}

const statuses = { pause: 'paused', resume: 'active', archive: 'archived' }
const ids = (value: unknown): value is string[] => Array.isArray(value) && value.every(id => typeof id === 'string')

/** Confirm only the exact seat or transition and snapshot cursor returned by preview. */
export function impact(result: Result | undefined, edit: Edit, team: TeamView): Impact | undefined {
  const data = result as Impact | undefined
  if (!data?.preview || data.team_id !== team.id || !Number.isSafeInteger(data.cursor) ||
    !ids(data.assignments) || !ids(data.requests) || !Array.isArray(data.changes)) return
  const changes = data.changes
  const { body } = edit
  if (edit.op === 'ops_team') {
    const action = body.action as Transition
    if (body.team_id === team.id && data.status === statuses[action] && changes.some(c =>
      c.type === 'Team' && c.id === team.id && c.reason === action && c.after.status === data.status)) return data
    return
  }
  if (edit.op !== 'ops_replace' || data.to !== body.to || !ids(data.ended) || !ids(data.dependent_ids)
    || typeof data.separate_copy !== 'boolean' || typeof data.stop_required !== 'boolean'
    || (data.workspace && (!ids(data.workspace.owned) || !ids(data.workspace.shared)))) return
  if (changes.some(c => c.type === 'Participation' && c.id === body.participation_id && c.reason === 'replaced')
    && changes.some(c => c.type === 'Participation' && c.reason === 'replacement' && c.after.agent_id === body.to)) return data
}
