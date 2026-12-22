import { label, placeLabel, replacementLabel, Revision } from './Display'
import { t } from '../../i18n/scope/aqua'
import { TH } from '../../components/ui'
import { memberGroups } from './graphData'
import type { ProjectView, TeamView } from './view'
import type { ReviewRequest } from './graphData'

export function requestStatus(r: ReviewRequest) {
  if (r.status === 'cancelled' || r.status === 'replaced') return t('Withdrawn')
  if (r.status === 'handover') return t('Transfer required')
  if (r.status === 'escalated') return t('Coordinator decision required')
  return label(r.status)
}

export function Queue({ view, hub }: { view: ProjectView; hub: string }) {
  const open = view.graph.requests.filter(r => r.to === hub && ['queued', 'assigned', 'handover'].includes(r.status))
  if (!open.length) return null
  return <details className="text-12 break-words">
    <summary className="cursor-pointer">{t('Queue')} · {open.length}</summary>
    {open.map(r => <p key={r.id}>{r.author === 'operator' ? label('operator') : r.author} · {requestStatus(r)}
      {r.round && ' · R' + r.round}{r.reason && ' · ' + r.reason}
      {r.attempts.filter(a => a.status !== 'closed').map(a => <span key={a.id}> · {a.executor} · {label(a.status)}</span>)}
      <code className="block text-11 text-tertiary">{r.id}</code>
    </p>)}
  </details>
}

export function Readiness({ view, names, local }: {
  view: ProjectView; names: Map<string, string>; local: Set<string>
}) {
  const work = new Set(view.graph.assignments.filter(a => local.has(a.from)).map(a => a.work))
  for (const request of view.graph.requests) if (local.has(request.from)) work.add(request.work)
  const items = view.graph.works.filter(w => work.has(w.id) && Object.keys(w.checks).length)
  if (!items.length) return null
  return <section className="flex flex-col gap-8 text-13 mt-16">
    {items.map(w => <div key={w.id}>
      <h3>{w.ready === undefined ? t('Results') : t('Required checks')}</h3>
      <strong>{w.goal}</strong><Revision value={w.revision} />
      {w.ready !== undefined && <strong> · {w.ready ? t('Ready') : t('Not ready')}</strong>}
      {Object.entries(w.checks).map(([id, result]) =>
        <p key={id}>{names.get(id) ?? id} · {result === 'unknown' ? t('Unknown') : label(result)}</p>)}
    </div>)}
  </section>
}

// Requests arrive in creation order. Keep concurrent work visible on the same line.
export function routeStatus(requests: ReviewRequest[]) {
  const current = requests.filter(r => !['completed', 'cancelled', 'replaced'].includes(r.status))
  return [...new Set((current.length ? current : requests.slice(-1)).map(r => {
    const round = r.round ? 'R' + r.round : ''
    if (r.status === 'queued') return t('In queue')
    if (r.status === 'assigned' && round) return round
    const status = r.status === 'completed' && r.reason === 'pass' ? 'PASS' : requestStatus(r)
    return [round, status].filter(Boolean).join(' · ')
  }))].join(', ')
}

function sourceLabel(source: string) {
  switch (source) {
    case 'cli': return t('CLI data')
    case 'agent': return t('Agent report')
    case 'timer': return t('Elapsed time')
    case 'server': return t('Server data')
    default: return label(source)
  }
}

export function WorkTable({ team }: { team: TeamView }) {
  const groups = memberGroups(team)
  if (!groups.length) return null
  const members = groups.flat()
  const sharing = new Map<string, Set<string>>()
  for (const m of members) {
    if (m.workspaceKind !== 'project' || !m.workspace) continue
    const users = sharing.get(m.workspace) ?? new Set<string>()
    users.add(m.id)
    sharing.set(m.workspace, users)
  }
  const present = [true, members.some(m => (m.cli && m.cli !== 'unknown') || m.model), members.some(m => m.workspace),
    members.some(m => m.branch), members.some(m => m.work), members.some(m => m.state),
    members.some(m => m.waits?.some(w => w.reason)), members.some(m => m.waits?.some(w => w.target))]
  const headers = [t('Agent and ID'), t('CLI and model'), t('Working folder'), t('Branch'),
    t('Current work'), t('State'), t('Wait reason'), t('Waiting for')]
  const missing = [...headers.filter((_, i) => !present[i]), 'SHA']
  const unknown = t('Unknown')
  return <div className="overflow-x-auto mt-16">
    <table className="w-full text-12 tabular text-left">
      <caption className="text-13 text-left font-medium">{t('Who works where')}</caption>
      <thead className={TH}><tr>{headers.filter((_, i) => present[i]).map(h => <th key={h} className="px-10 py-6">{h}</th>)}</tr></thead>
      <tbody>{groups.map(group => {
        const { name, id, cli, model, state } = group[0]!
        const waits = group.flatMap(m => m.waits ?? [])
        // Neither the workspace base nor the submitted revision describes current HEAD.
        const cells = [[name, replacementLabel(group[0]!.replacement), id].filter(Boolean), [cli, model], group.map(m => {
          if (!m.workspace) return
          const kind = placeLabel(m.workspaceKind, sharing.get(m.workspace)?.size)
          return kind ? <><span>{kind}</span><div>{m.workspace}</div></> : m.workspace
        }),
          group.map(m => m.branch), group.map(m => m.work),
          state ? [label(state.status), sourceLabel(state.source), new Date(state.at).toLocaleString()] : [],
          waits.map(w => w.reason), waits.map(w => w.target)]
        return <tr key={id} className="border-t border-border-subtle align-top">
          {cells.map((values, column) => present[column] && <td key={headers[column]} className="px-10 py-6 min-w-96 [overflow-wrap:anywhere]">
            {(values.length ? values : [undefined]).map((value, i) =>
              <div key={i}>{value && value !== 'unknown' ? value : <span title={unknown} aria-label={unknown}>—</span>}</div>)}
          </td>)}
        </tr>
      })}</tbody>
    </table>
    {!!missing.length && <p className="text-12 text-secondary">{t('Server has not supplied {fields}', { fields: missing.join(', ') })}</p>}
  </div>
}
