import { known, label, Revision, Stamp } from './Display'
import { t, tn } from '../../i18n/scope/aqua'
import { DAY_MS } from '../../utils/dateUtils'
import { Intake } from './Availability'
import { agentName } from './graphData'
import { stuckQueue } from './memberState'
import type { HubView, ProjectView, TeamView } from './view'
import type { ReviewRequest } from './graphData'

export function requestStatus(r: ReviewRequest) {
  if (r.status === 'cancelled' || r.status === 'replaced') return t('Withdrawn')
  if (r.status === 'handover') return t('Transfer required')
  if (r.status === 'escalated') return t('Coordinator decision required')
  return label(r.status)
}

/** What turning team mode on let go. A day later it is said only while something waits. Left is not the same as read. */
export function ModeTurnedOn({ view }: { view: ProjectView }) {
  const { at, teams } = view.modeEnabled ?? {}
  if (!at || !teams) return null
  const waited = teams.reduce((sum, row) => sum + row.waited, 0)
  const waiting = teams.reduce((sum, row) => sum + row.waiting, 0)
  if (!waiting && Date.now() - Date.parse(at) > DAY_MS) return null
  const share = teams.filter(row => row.waited)
    .map(row => `${view.teams.find(team => team.id === row.team_id)?.name ?? row.team_id} ${row.waited}`).join(', ')
  return <p className="m-0 text-12 text-secondary break-words">
    {t('Team mode turned on')} <Stamp at={at} /> · {waited ? tn(waited, '{n} was waiting', '{n} were waiting') + ': ' + share : t('nothing was waiting')}
    {!!waiting && ' · ' + tn(waiting, '{n} waiting now', '{n} waiting now')}
  </p>
}

export function Queue({ view, team, hub }: { view: ProjectView; team: TeamView; hub: HubView }) {
  const open = view.graph.requests.filter(r => r.to === hub.id && ['queued', 'assigned', 'handover'].includes(r.status))
  if (!open.length) return null
  // A full critic frees up by itself. A hub where nobody takes requests waits for the operator.
  const stuck = stuckQueue(view, hub)
  return <details className="text-12 break-words" open={stuck}>
    <summary className="cursor-pointer">{t('Queue')} · {open.length}</summary>
    {open.map(r => <p key={r.id}>{r.author === 'operator' ? label('operator') : agentName(view, r.author)} · {requestStatus(r)}
      {r.round && ' · R' + r.round}{r.why && ' · ' + r.why}
      {r.attempts.filter(a => a.status !== 'closed').map(a => <span key={a.id}> · {agentName(view, a.executor)} · {label(a.status)}</span>)}
      <code className="block text-11 text-tertiary">{r.id}</code>
    </p>)}
    {stuck && <div className="flex flex-col gap-4 mt-4">
      <p role="status">{t('Nobody in this hub takes requests.')}</p>
      {view.permission(team.id, 'ops_graph').allowed && hub.members.map(member => member.seat &&
        <Intake key={member.id} {...{ member, team, view }} seat={member.seat} named />)}
    </div>}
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
    // A review that asked for changes is over, but its outcome is the news.
    const status = (r.status === 'completed' && known(r.reason)) || requestStatus(r)
    return [round, status].filter(Boolean).join(' · ')
  }))].join(', ')
}
