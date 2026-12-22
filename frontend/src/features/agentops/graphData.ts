import type { Member, TeamView } from './view'

type Row = Record<string, unknown>
const text = (v: unknown) => typeof v === 'string' ? v : ''

export interface AssignmentView {
  id: string
  from: string
  work: string
  goal: string
  version: number
  revision: unknown
}

export const rowsByType = (objects: Row[]) => (kind: string) => objects.filter(o => o.type === kind)

export function graphData(objects: Row[], assignments: AssignmentView[] = []) {
  const rows = rowsByType(objects)
  const rule = (o: Row) => ({
    id: String(o.id), version: Number(o.version), purpose: text(o.purpose),
    sender: text(o.sender_instruction), receiver: text(o.receiver_instruction),
    trigger: text(o.trigger), result: text(o.expected_result), limit: Number(o.max_rounds) || undefined,
    escalation: text(o.escalation_hub_id),
  })
  const types = rows('ConnectionType').map(rule)
  const attempts = rows('Attempt')
  const works = rows('Work').map(w => ({
    id: text(w.id), goal: text(w.goal), revision: w.revision,
    checks: (w.checks ?? {}) as Record<string, string>,
    ready: typeof w.ready === 'boolean' ? w.ready : undefined,
  }))
  const requests = rows('Request').map(r => ({
    id: text(r.id), version: Number(r.version), author: text(r.author), status: text(r.status),
    from: text(r.from_hub), to: text(r.to_hub), reason: text(r.reason),
    work: text(r.work_id), assignment: text(r.assignment_id), revision: r.revision,
    connection: text(r.connection_id), round: Number(r.round) || undefined, replacement: text(r.replacement_id),
    rules: r.rules && typeof r.rules === 'object' ? rule(r.rules as Row) : undefined,
    attempts: attempts.filter(a => a.request_id === r.id).map(a => ({
      id: text(a.id), executor: text(a.executor), round: Number(a.round), revision: a.revision,
      status: text(a.status), outcome: text(a.outcome), evidence: text(a.evidence),
      findings: Array.isArray(a.findings) ? a.findings.map(String) : [],
      late: Array.isArray(a.late_results) ? a.late_results as Row[] : [],
    })),
  }))
  const connections = rows('Connection').flatMap(o => {
    const rules = types.find(r => r.id === o.type_id)
    const history = requests.filter(r => r.connection === o.id)
    if (!o.enabled && !history.length) return []
    return [{
      from: text(o.from_hub), to: text(o.to_hub), id: String(o.id), rules, enabled: !!o.enabled,
      requests: history,
    }]
  })
  const loose = requests.filter(r => !connections.some(c => c.id === r.connection))
  for (const r of loose) {
    const id = JSON.stringify([r.connection, r.from, r.to, r.rules?.id])
    const line = connections.find(c => c.id === id)
    if (line) line.requests.push(r)
    else connections.push({ id, from: r.from, to: r.to, rules: r.rules, enabled: false, requests: [r] })
  }
  return { types, connections, assignments, requests, works }
}

export type GraphData = ReturnType<typeof graphData>
export type ReviewRequest = GraphData['requests'][number]

export function memberGroups(team: TeamView) {
  const groups = new Map<string, Member[]>()
  for (const hub of team.hubs) for (const member of hub.members) {
    const group = groups.get(member.id) ?? []
    group.push(member)
    groups.set(member.id, group)
  }
  return [...groups.values()]
}
