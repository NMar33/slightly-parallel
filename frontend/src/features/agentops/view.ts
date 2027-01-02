import type { RegistryData } from './registryData'
import type { LaunchItem } from './commands'
import type { GraphData } from './graphData'
import type { TermStall } from '../../lib/terminal'

/** The workspace types of the server contract, in the order of the launch form. */
export const WORKSPACE_KINDS = ['project', 'directory', 'worktree', 'existing'] as const
export type WorkspaceKind = typeof WORKSPACE_KINDS[number]

export interface Seat {
  id: string
  version: number
  workspaceVersion?: number
}

/** One open assignment of a participant. */
export interface Job {
  id: string
  version: number
  goal: string
  status: string
  goAt?: string
  startedAt?: string
  /** Told about, or about to be, and not accepted yet. The server decides. */
  untaken?: boolean
}

export interface TeamFacts {
  active_member?: boolean
  replacement?: { successor_id: string | null; successor_name?: string | null; at: string } | null
}

/** One observed fact. A null value is unknown: it must never read as good news. */
export interface Fact<T> { value: T | null; source: string; at?: string | null }

export type Zone = 'green' | 'yellow' | 'red'
/** Above `green` the context is large, from `red` on it is due for a compact. */
export interface ContextPolicy { green: number; red: number }
/** The size of a chat's context after its last turn. The server decides the zone. */
export interface ContextFact extends ContextPolicy {
  tokens: number
  zone: Zone
  /** The provider's one-hour cache is gone: the next turn reads the whole context again. */
  cache_cold: boolean
  last_turn_at?: string | null
}

/** Participation.overview of the server. Free texts can be withheld, so each is optional. */
export interface Overview {
  context?: ContextFact | null
  last_event?: Fact<string>
  /** Present only past the server's own threshold. */
  quiet_s?: Fact<number>
  waiting?: (Fact<{ kind: string; id: string | null }> & { reason?: string | null })[]
  reviews?: (Fact<string> & { request_id: string; round: number; revision: unknown })[]
  place?: Fact<string> & { directory?: string }
  head?: Fact<string> & { ref?: string | null }
  delivery?: Fact<number> & { oldest_at?: string | null; reason?: string }
  terminal?: Fact<TermStall['code'] | 'no_known_stall'> & { since?: string | null; question?: string | null; text?: string | null }
  error?: Fact<string>
}

export interface Wait { reason?: string; target?: string; hidden?: boolean; since?: string; source?: string }

export interface Member extends TeamFacts {
  overview?: Overview
  helpers?: import('./helperRecords').HelperRecords
  seat?: Seat
  id: string
  name: string
  role?: string
  cli?: string
  model?: string
  workspace?: string
  workspaceId?: string
  workspaceKind?: WorkspaceKind
  branch?: string
  work?: string
  jobs?: Job[]
  wait?: string
  waits?: Wait[]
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
  /** Connection types it takes one-time requests of. */
  inbound: string[]
  manager?: string
  /** The command of a check that the server runs here. Such a place has no participants. */
  argv?: string[]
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
  context_policy?: ContextPolicy | null
  /** Names the server suggests for a launch. Without one the names are typed. */
  branch_template?: string | null
  path_template?: string | null
  tiers?: Record<string, ModelChoice>
  model_defaults?: ModelChoice
}

export interface TeamView {
  status?: string
  launches: { id: string; items: LaunchItem[] }[]
  defaults: ModelChoice
  /** The context limits in force for the team. The server fills in the project's. */
  context?: ContextPolicy
  version: number
  id: string
  projects: string[]
  name: string
  hubs: HubView[]
}

/** The last time the operator turned team mode on: what waited for each team then, and what waits for it now. */
export interface ModeEnabled {
  at: string
  teams: { team_id: string; waited: number; waiting: number }[]
}

export interface ProjectView {
  /** What the server called this answer. Sent back to ask whether anything changed. */
  etag?: string
  cursor?: number
  enabled: boolean
  project: string
  graph: GraphData
  pending: { id: string; name: string; status: string }[]
  teams: TeamView[]
  settings: ProjectSettings
  /** The CLIs the server can launch. */
  clis: string[]
  registry?: RegistryData
  modeEnabled?: ModeEnabled | null
  roles: RoleOption[]
  agents: AgentOption[]
  permission: (id: string, action: string) => Permission
}

export interface Option {
  id: string
  name: string
}

export interface AgentOption extends Option {
  grants: { id: string; version: number; parent?: string; actions: string[]; issuer?: string; scope?: Values; expires?: string }[]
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
