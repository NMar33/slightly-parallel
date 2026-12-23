import type { rowsByType } from './graphData'

export interface Candidate { kind: 'directory' | 'worktree' | 'branch'; address: string; repository?: string | null; released_at?: string | null }

/** Null while Registry is off. */
export type Scan = {
  status: 'not_run' | 'ok' | 'partial' | 'error'
  at: string | null
  errors: number
  candidates?: Candidate[]
} | null

/** Statuses of a resource that is still in use, as the server counts them. */
const LIVE_STATUSES: readonly string[] = ['active', 'review']
export const isLive = (resource: Resource) => LIVE_STATUSES.includes(resource.status)

export interface Resource {
  id: string
  version: number
  kind: 'branch' | 'worktree' | 'directory' | 'environment'
  address: string
  repository?: string | null
  /** Of a worktree. A null base is unknown to the server. */
  ref?: string | null
  base_sha?: string | null
  purpose: string | null
  creator: string | null
  owner: string | null
  created_at: string
  expires_at?: string | null
  status: 'candidate' | 'active' | 'review' | 'released'
  discrepancy?: string | null
  work_ids?: string[]
  remaining_users?: number
  history?: { at: string; owner: string | null; version: number }[]
}

interface Workspace {
  id: string
  directory: string
  owned: string[]
  shared: string[]
  writer_id?: string | null
  ref?: string | null
  repository?: string | null
  base_sha?: string | null
}

interface Use {
  id: string
  resource_id: string
  workspace_id?: string | null
  agent_id: string | null
}

export function registryData(rows: ReturnType<typeof rowsByType>, project: string,
  agents: { agent_id: string; name?: string | null }[], scan?: Scan) {
  const resources = rows('Resource').filter(row => row.project === project) as unknown as Resource[]
  const workspaces = rows('Workspace').filter(row => row.project === project) as unknown as Workspace[]
  const uses = rows('Use') as unknown as Use[]
  const names = new Map(agents.map(a => [a.agent_id, a.name]))
  return { resources, workspaces, uses, names, scan }
}

export type RegistryData = ReturnType<typeof registryData>

/** The resources in use that an agent answers for, and those they only use. */
export function heldBy(data: RegistryData | undefined, agent: string) {
  const live = data?.resources.filter(isLive) ?? []
  const uses = new Set(data?.uses.filter(use => use.agent_id === agent).map(use => use.resource_id))
  return { owned: live.filter(r => r.owner === agent), used: live.filter(r => r.owner !== agent && uses.has(r.id)) }
}
