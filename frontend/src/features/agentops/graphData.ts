import type { Delivery } from '../../lib/messages'
import { whyText } from './reasons'
import type { Member, ProjectView, TeamView, Values } from './view'

type Row = Record<string, unknown>
const text = (v: unknown) => typeof v === 'string' ? v : ''

export interface AssignmentView {
  id: string
  from: string
  work: string
  goal: string
  version: number
  revision: unknown
  hasWorkspace?: boolean
  repository?: string
}

/** Readable text for pre-filling the optional revision input from a Revision object. */
export function revisionText(value: unknown): string {
  const r = value as Values | undefined
  if (!r || typeof r !== 'object') return ''
  if (r.kind === 'code' && typeof r.sha === 'string') return r.sha
  if (r.kind === 'note' && typeof r.note_id === 'string')
    return r.version ? `${r.note_id}:${r.version}` : r.note_id
  if (r.kind === 'result' && typeof r.result_id === 'string') return r.result_id
  return ''
}

/**
 * Turn an optional revision input back into a server Revision object.
 * Empty input returns `undefined` so the server resolves HEAD from the sender's workspace.
 */
export function buildRevision(input: string, initial: unknown, repository: string): unknown {
  const trimmed = input.trim()
  if (!trimmed) return undefined
  if (initial && trimmed === revisionText(initial)) return initial
  const existing = initial as Values | undefined
  if (existing?.kind === 'result') return { ...existing, result_id: trimmed }
  const note = /^(nt_[0-9a-z_]{3,40})(?::([1-9]\d*))?$/.exec(trimmed)
  if (note) {
    const [, note_id, ver] = note
    const version = ver ? Number(ver)
      : existing?.kind === 'note' && existing.note_id === note_id && Number(existing.version) > 0
        ? Number(existing.version) : 1
    return { kind: 'note', note_id, version }
  }
  const repo = (existing?.kind === 'code' && typeof existing.repository === 'string' && existing.repository) || repository
  return { kind: 'code', repository: repo, sha: trimmed }
}

/** One pass over the rows. A group keeps their order, so its first row is what `find` would return. */
export function groupBy<T, K>(rows: readonly T[], key: (row: T) => K) {
  const groups = new Map<K, T[]>()
  for (const row of rows) {
    const id = key(row)
    const group = groups.get(id)
    if (group) group.push(row)
    else groups.set(id, [row])
  }
  return groups
}

export function rowsByType(objects: Row[]) {
  const groups = groupBy(objects, o => o.type)
  return (kind: string): readonly Row[] => groups.get(kind) ?? []
}

export function graphData(objects: Row[], assignments: AssignmentView[] = []) {
  const rows = rowsByType(objects)
  const rule = (o: Row) => ({
    id: String(o.id), version: Number(o.version), purpose: text(o.purpose),
    sender: text(o.sender_instruction), receiver: text(o.receiver_instruction),
    trigger: text(o.trigger), result: text(o.expected_result), limit: Number(o.max_rounds) || undefined,
    escalation: text(o.escalation_hub_id),
  })
  const types = rows('ConnectionType').map(rule)
  const typesById = groupBy(types, r => r.id)
  const attempts = groupBy(rows('Attempt'), a => a.request_id)
  const works = rows('Work').map(w => ({
    id: text(w.id), goal: text(w.goal), task: text(w.task_id), revision: w.revision,
    checks: (w.checks ?? {}) as Record<string, string>,
    ready: typeof w.ready === 'boolean' ? w.ready : undefined,
  }))
  const requests = rows('Request').map(r => ({
    id: text(r.id), version: Number(r.version), author: text(r.author), status: text(r.status),
    from: text(r.from_hub), to: text(r.to_hub), reason: text(r.reason), code: text(r.reason_code), why: whyText(r),
    work: text(r.work_id), assignment: text(r.assignment_id), revision: r.revision,
    connection: text(r.connection_id), round: Number(r.round) || undefined, replacement: text(r.replacement_id),
    rules: r.rules && typeof r.rules === 'object' ? rule(r.rules as Row) : undefined,
    attempts: (attempts.get(r.id) ?? []).map(a => ({
      id: text(a.id), executor: text(a.executor), round: Number(a.round), revision: a.revision,
      assignedAt: text(a.assigned_at), closedAt: text(a.closed_at),
      status: text(a.status), outcome: text(a.outcome), evidence: text(a.evidence),
      findings: Array.isArray(a.findings) ? a.findings.map(String) : [],
      late: Array.isArray(a.late_results) ? a.late_results as Row[] : [],
    })),
  }))
  const histories = groupBy(requests, r => r.connection)
  const connections = rows('Connection').flatMap(o => {
    const rules = typesById.get(String(o.type_id))?.[0]
    const history = histories.get(String(o.id)) ?? []
    if (!o.enabled && !history.length) return []
    return [{
      from: text(o.from_hub), to: text(o.to_hub), id: String(o.id), rules, enabled: !!o.enabled,
      requests: history,
    }]
  })
  const known = new Set(connections.map(c => c.id))
  const loose = groupBy(requests.filter(r => !known.has(r.connection)),
    r => JSON.stringify([r.connection, r.from, r.to, r.rules?.id]))
  for (const [id, group] of loose) {
    const { from, to, rules } = group[0]!
    connections.push({ id, from, to, rules, enabled: false, requests: group })
  }
  const subscriptions = rows('Subscription').filter(s => s.enabled).map(s => ({
    id: text(s.id), recipient: s.recipient as { kind: string; id: string }, events: (s.events as string[] | undefined) ?? [],
    delivery: text(s.delivery) as Delivery, teams: ((s.scope as { team_ids?: string[] | null } | undefined)?.team_ids) ?? [],
  }))
  return { types, connections, assignments, requests, works, subscriptions }
}

export type GraphData = ReturnType<typeof graphData>
export type Route = GraphData['connections'][number]
export type Subscription = GraphData['subscriptions'][number]
export type ReviewRequest = GraphData['requests'][number]

/** The name of an agent of this project, or its ID. */
export const agentName = (view: ProjectView, id: string) => view.agents.find(a => a.id === id)?.name ?? id

export const roleName = (view: ProjectView, id?: unknown) => view.roles.find(r => r.id === id)?.name

/** Hub ID → name. Seen from a team, a hub of another team is named with that team. */
export const hubNames = (view: ProjectView, team?: TeamView) => new Map(view.teams.flatMap(group => group.hubs.map(h =>
  [h.id, !team || group.id === team.id ? h.name : group.name + ' · ' + h.name] as const)))

export function memberGroups(team: TeamView) {
  const groups = new Map<string, Member[]>()
  for (const hub of team.hubs) for (const member of hub.members) {
    const group = groups.get(member.id) ?? []
    group.push(member)
    groups.set(member.id, group)
  }
  return [...groups.values()]
}
