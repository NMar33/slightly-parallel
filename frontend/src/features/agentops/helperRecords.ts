import type { rowsByType } from './graphData'
import type { Values } from './view'

type Rows = ReturnType<typeof rowsByType>
interface Intent {
  id: string; parent_id: string; work: string; purpose: string; role: string; round: number; count: number; model?: string
}
interface Observation {
  id: string; intent_id?: string; source: 'cli' | 'parent' | 'timer' | 'unknown'; fact: string; at: string
}

export function helperRecords(rows: Rows, project: string) {
  const intents = rows('Intent') as unknown as Intent[]
  const observations = rows('Observation') as unknown as Observation[]
  const jobs = rows('Assignment')
  const requests = rows('Request')
  const attempts = rows('Attempt')
  const works = rows('Work').filter(w => w.project === project)
  return (seat: Values, fields?: Values) => {
    const enabled = typeof fields?.enabled === 'boolean' ? fields.enabled : undefined
    const count = typeof fields?.count === 'number' ? fields.count : undefined
    const records = intents.flatMap(intent => {
      if (intent.parent_id !== seat.agent_id) return []
      const work = works.find(w => w.id === intent.work)
      if (!work) return []
      const assigned = jobs.some(a => a.participation_id === seat.id && a.work_id === work.id)
      const reviewed = requests.some(r => r.to_hub === seat.hub_id && r.work_id === work.id &&
        attempts.some(a => a.executor === seat.agent_id && a.request_id === r.id))
      if (!assigned && !reviewed) return []
      return [{ intent, goal: String(work.goal), facts: observations.filter(o => o.intent_id === intent.id) }]
    })
    if (enabled !== undefined || count !== undefined || records.length) return { enabled, count, records }
  }
}

export type HelperRecords = NonNullable<ReturnType<ReturnType<typeof helperRecords>>>
