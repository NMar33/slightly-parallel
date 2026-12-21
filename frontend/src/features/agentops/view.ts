export interface Member {
  id: string
  name: string
  role?: string
  cli?: string
  model?: string
  workspace?: string
  branch?: string
  work?: string
  wait?: string
  state?: { status: string; source: string; at: string }
  /** Present only when the server allows opening this terminal. */
  terminal?: string
  reason?: string
}

export interface HubView {
  id: string
  name: string
  purpose: string
  manager?: string
  members: Member[]
  blocked?: string
  failures: { id: string; name: string; reason: string }[]
}

export interface TeamView {
  version: number
  id: string
  name: string
  hubs: HubView[]
}

export interface ProjectView {
  enabled: boolean
  project: string
  pending: { id: string; label: string }[]
  teams: TeamView[]
  roles: Option[]
  agents: AgentOption[]
  permission: (id: string, action: string) => Permission
}

export interface Option {
  id: string
  name: string
}

export interface AgentOption extends Option {
  grants: { id: string; actions: string[]; expires?: string }[]
  sessionRef: string
  role?: string
  roleVersion?: number
  terminal?: string
}

export interface Permission {
  allowed: boolean
  reason?: string
}
