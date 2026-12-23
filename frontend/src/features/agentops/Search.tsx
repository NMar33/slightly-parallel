import { useState } from 'react'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import type { ProjectView, TeamView } from './view'

export interface Found { key: string; team: TeamView; hub?: { id: string; name: string }; field: string; text: string }

/** What of this project's teams carries the words: any part of a value, in any case. */
export function find(view: ProjectView, query: string): Found[] {
  const words = query.trim().toLowerCase()
  if (!words) return []
  const tasks = new Map(view.graph.works.map(w => [w.id, w.task]))
  return view.teams.flatMap(team => {
    const found: Found[] = []
    const look = (hub: Found['hub'], id: string, fields: [string, string | undefined][]) => {
      const hit = fields.find(([, value]) => value?.toLowerCase().includes(words))
      if (hit) found.push({ key: [team.id, hub?.id, id].join(' '), team, hub, field: hit[0], text: [...new Set([fields[0]![1], hit[1]])].filter(Boolean).join(' · ') })
    }
    look(undefined, team.id, [[t('Team'), team.name], ['ID', team.id]])
    for (const hub of team.hubs) {
      look(hub, hub.id, [[t('Hub'), hub.name], ['ID', hub.id]])
      for (const m of hub.members) look(hub, m.id, [[t('Agent'), m.name], ['ID', m.id], [t('Branch'), m.branch], [t('Working folder'), m.workspace]])
      for (const a of view.graph.assignments) if (a.from === hub.id) look(hub, a.id, [[t('Assignment'), a.goal], ['ID', a.id], [t('Work'), a.work], [t('Task'), tasks.get(a.work)]])
    }
    return found
  })
}

export function Search({ view, open }: { view: ProjectView; open: (found: Found) => void }) {
  const [query, type] = useState('')
  const found = find(view, query)
  return <div className="flex flex-col gap-8 text-13">
    <label className={FIELD_LABEL}>{t('Search')}
      <input type="search" className={FIELD} aria-label={t('Search AgentOps')} placeholder={t('Name, ID, task or branch')}
        value={query} onChange={e => type(e.target.value)} /></label>
    {query.trim() && <div role="status" className="flex flex-col items-start gap-4">
      {!found.length && t('Nothing found')}
      {found.map(row => <Button key={row.key} variant="link" size="bare" className="text-left" onClick={() => open(row)}>
        {[row.field, row.text].join(' · ')} <span className="text-secondary">{[row.team.name, row.hub?.name].filter(Boolean).join(' · ')}</span>
      </Button>)}
    </div>}
  </div>
}
