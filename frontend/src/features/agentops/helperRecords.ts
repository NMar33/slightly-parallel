import { groupBy, type rowsByType } from './graphData'
import type { Values } from './view'

type Rows = ReturnType<typeof rowsByType>
interface Intent {
  id: string; parent_id: string; work: string; purpose: string; role: string; round: number; count: number; model?: string
}
interface Observation {
  id: string; intent_id?: string; source: 'cli' | 'parent' | 'timer' | 'unknown'; fact: string; at: string; external_id?: string | null
}

export function helperRecords(rows: Rows, project: string) {
  const intents = groupBy(rows('Intent') as unknown as Intent[], i => i.parent_id)
  const observations = groupBy(rows('Observation') as unknown as Observation[], o => o.intent_id)
  const works = groupBy(rows('Work').filter(w => w.project === project), w => w.id)
  const key = (...ids: unknown[]) => JSON.stringify(ids)
  const assigned = new Set(rows('Assignment').map(a => key(a.participation_id, a.work_id)))
  const requests = groupBy(rows('Request'), r => r.id)
  const reviewed = new Set(rows('Attempt').flatMap(a =>
    (requests.get(a.request_id) ?? []).map(r => key(r.to_hub, r.work_id, a.executor))))
  return (seat: Values, fields?: Values) => {
    const enabled = typeof fields?.enabled === 'boolean' ? fields.enabled : undefined
    const count = typeof fields?.count === 'number' ? fields.count : undefined
    const records = (intents.get(String(seat.agent_id)) ?? []).flatMap(intent => {
      const work = works.get(intent.work)?.[0]
      if (!work) return []
      if (!assigned.has(key(seat.id, work.id)) && !reviewed.has(key(seat.hub_id, work.id, seat.agent_id))) return []
      return [{ intent, goal: String(work.goal), open: work.status === 'open', facts: observations.get(intent.id) ?? [] }]
    })
    if (enabled !== undefined || count !== undefined || records.length) return { enabled, count, records }
  }
}

export type HelperRecords = NonNullable<ReturnType<ReturnType<typeof helperRecords>>>

/** Helpers somebody saw on work that is still open. What was only planned, or is over, is history. */
export function seenHelpers({ records }: HelperRecords) {
  return records.reduce((sum, { open, facts }) => {
    const seen = facts.filter(f => f.source === 'cli' || f.source === 'parent')
    if (!open || !seen.length) return sum
    // The parent confirms each launch by its ID, and the CLI reports the same one again.
    const ids = new Set(seen.flatMap(f => f.external_id || []))
    return sum + (ids.size || 1)
  }, 0)
}
