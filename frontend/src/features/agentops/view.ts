import type { RegistryData } from './registryData'
import type { LaunchItem } from './commands'
import type { GraphData } from './graphData'

export interface Seat {
  id: string
  version: number
  workspaceVersion?: number
}

export interface TeamFacts {
  active_member?: boolean
  replacement?: { successor_id: string | null; successor_name?: string | null; at: string } | null
}

export interface Member extends TeamFacts {
  helpers?: import('./helperRecords').HelperRecords
  seat?: Seat
  id: string
  name: string
  role?: string
  cli?: string
  model?: string
  workspace?: string
  workspaceId?: string
  workspaceKind?: 'project' | 'worktree'
  branch?: string
  work?: string
  wait?: string
  waits?: { reason?: string; target?: string }[]
  busy?: number
  capacity?: number
  availability?: string
  state?: { status: string; source: string; at: string }
  /** Present only when the server allows opening this terminal. */
  terminal?: string
  reason?: string
}

export interface HubView {
  vacant?: Seat[]
  id: string
  name: string
  purpose: string
  manager?: string
  members: Member[]
  blocked?: string
  failures: { id: string; name: string; reason: string }[]
}

export type Values = Record<string, unknown>
export interface RoleOption extends Option { version: number; builtin: boolean; fields: Values }
export interface ModelChoice { cli?: string; model?: string; tier?: string; reasoning?: string | number | boolean }
export interface ProjectSettings {
  version?: number
  registry?: boolean
  create_roots?: string[]
  scan_roots?: string[]
  scan_active?: boolean
  scan_interval_minutes?: number
  escalation_minutes?: number
  base?: string | null
  tiers?: Record<string, ModelChoice>
  model_defaults?: ModelChoice
}

export interface TeamView {
  status?: string
  launches: { id: string; items: LaunchItem[] }[]
  defaults: ModelChoice
  version: number
  id: string
  name: string
  hubs: HubView[]
}

export interface ProjectView {
  cursor?: number
  enabled: boolean
  project: string
  graph: GraphData
  pending: { id: string; label: string }[]
  teams: TeamView[]
  settings: ProjectSettings
  registry?: RegistryData
  roles: RoleOption[]
  agents: AgentOption[]
  permission: (id: string, action: string) => Permission
}

export interface Option {
  id: string
  name: string
}

export interface AgentOption extends Option {
  grants: { id: string; version: number; parent?: string; actions: string[]; issuer?: string; scope?: string; expires?: string }[]
  sessionRef: string
  role?: string
  roleName?: string
  roleVersion?: number
  templateVersion?: number
  effective: Values
  sources: Values
  overrides: Values
  terminal?: string
}

export interface Permission {
  allowed: boolean
  reason?: string
}
