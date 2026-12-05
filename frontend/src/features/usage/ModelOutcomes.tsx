import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { getJson } from '../../lib/getJson'
import { t } from '../../i18n/scope/system'
import { VIEW_COLUMNS, normalizeStatus } from '../project/kanban/model'
import { useTaskOpener } from '../agents/parts'
import type { UsageRange } from './data'

interface Outcome {
  id: string
  title: string
  project: string
  status: string
  started_at: string
  first_accepted_at: string | null
  elapsed_seconds: number
  acceptances: number
  reopenings: number
  archived: boolean
  models: string[]
}

interface Report {
  as_of: string
  tasks: Outcome[]
  started_before: number
  without_start: number
}

export function ModelOutcomes({ project, range }: { project: string; range: UsageRange }) {
  const [expanded, setExpanded] = useState(false)
  const [visible, setVisible] = useState(25)
  const [taskProject, setTaskProject] = useState(project)
  const { open, modal } = useTaskOpener(taskProject)
  const q = useQuery({
    queryKey: ['model-outcomes', project, range],
    queryFn: ({ signal }) => getJson<Report>(`/api/usage/outcomes?project=${encodeURIComponent(project || 'all')}&range=${range}`, signal),
    enabled: expanded,
    staleTime: 60_000,
  })
  return <section className="rounded-card border border-border-subtle bg-surface px-16 py-12">
    <details onToggle={e => setExpanded(e.currentTarget.open)}>
      <summary className="cursor-pointer">{t('Task outcomes and models')}</summary>
      {q.isLoading && <p>{t('Loading…')}</p>}
      {q.isError && <button onClick={() => void q.refetch()}>{t('Could not load outcomes. Retry')}</button>}
      {q.data && <>
        <p className="text-12 text-secondary">{t('First observed starts: {starts}. Accepted at least once by the operator: {accepted}. Reopened: {reopened}.', {
          starts: q.data.tasks.length, accepted: q.data.tasks.filter(x => x.acceptances > 0).length,
          reopened: q.data.tasks.filter(x => x.reopenings > 0).length,
        })}</p>
        <p className="text-12 text-secondary">{t('Started before this period: {before}. No recorded start: {missing}.', {
          before: q.data.started_before, missing: q.data.without_start,
        })}</p>
        <p className="text-12 text-secondary">{t('Models are observed on linked start or completion turns. Authorship and relative quality are still unknown.')}</p>
        <p className="text-12 text-secondary">{t('Tasks with an observed model: {known} of {total}. As of {time}.', { known: q.data.tasks.filter(task => task.models.length > 0).length, total: q.data.tasks.length, time: q.data.as_of.replace('T', ' ') })}</p>
        <div className="overflow-x-auto"><table className="w-full text-left text-12">
          <thead><tr>{[t('Task'), t('Board status'), t('First observed start'), t('First operator acceptance'), t('Observed models')].map(h => <th key={h}>{h}</th>)}</tr></thead>
          <tbody>{q.data.tasks.slice(0, visible).map(task => <tr key={task.id}>
            <td><button className="text-left hover:underline" onClick={() => { setTaskProject(task.project); open(task.id) }}>{task.title || task.id}</button></td>
            <td>{task.archived ? t('Archived') : VIEW_COLUMNS.workflow.find(col => col.key === normalizeStatus(task.status))?.label || task.status}</td>
            <td>{task.started_at.replace('T', ' ')}</td>
            <td>{task.first_accepted_at?.replace('T', ' ') || '—'}</td>
            <td>{task.models.join(', ') || '—'}</td>
          </tr>)}</tbody>
        </table></div>
        {q.data.tasks.length > visible && <button onClick={() => setVisible(visible + 25)}>{t('Show more')}</button>}
      </>}
    </details>{modal}
  </section>
}
