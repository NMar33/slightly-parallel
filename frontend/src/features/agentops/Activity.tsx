import { known, label, placeLabel, replacementLabel, Revision, localTime, Stamp } from './Display'
import { useState, type ReactNode } from 'react'
import { t, tn } from '../../i18n/scope/aqua'
import { Button } from '../../components/primitives/Button'
import { TH } from '../../components/ui'
import { waitAge, waitingCount, waitingReason, type WaitingMessage } from '../../lib/waitingMessages'
import { DAY_MS } from '../../utils/dateUtils'
import { duration } from '../../utils/format'
import { STALL_WORD, stallFor, stallLine } from '../terminal/stall'
import { Access } from './Access'
import { Jobs } from './Assignments'
import { Intake } from './Availability'
import { MessageAgent } from './MessageAgent'
import { memberGroups, agentName } from './graphData'
import { heldBy } from './registryData'
import type { AgentOption, HubView, Member, Overview, ProjectView, TeamView, Wait } from './view'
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
  const stuck = open.some(r => r.status === 'queued' && r.code === 'no_available_participant')
    && !hub.members.some(m => m.availability === 'available')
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

/** One line for a quiet fact. What explains a problem opens under it. */
function More({ line, children }: { line: ReactNode; children: ReactNode }) {
  return <details><summary className="cursor-pointer">{line}</summary>{children}</details>
}

/** The branch and commit on disk. The branch recorded with the workspace is named only when it differs. */
function Head({ facts }: { facts: Overview }) {
  const { head, place } = facts
  const branch = head?.ref ?? (head?.value ? 'HEAD' : undefined)
  const short = (ref: string) => ref.replace(/^refs\/heads\//, '')
  return <>
    <div>{branch ? short(branch) : t('Unknown')}</div>
    {head?.value && <code title={head.value}>{head.value.slice(0, 7)}</code>}
    {branch && place?.value && place.value !== branch && <div className="text-secondary">{t('Workspace')} · {t('Branch')} · {short(place.value)}</div>}
  </>
}

function Reviews({ reviews }: { reviews: NonNullable<Overview['reviews']> }) {
  return <More line={`${label('review')} · ${reviews.length}`}>
    {reviews.map((r, i) => <div key={i}>R{r.round} · {r.value ? label(r.value) : t('Unknown')}<Revision value={r.revision} /></div>)}
  </More>
}

function Target({ wait }: { wait: Wait }) {
  return <div>
    <span>{wait.hidden ? t('Recipient hidden') : wait.target ?? t('Unknown')}</span>
    {wait.reason && <div className="text-secondary">{wait.reason}</div>}
    {wait.since && <div className="text-secondary"><Stamp at={wait.since} ago /></div>}
  </div>
}

function Undelivered({ fact }: { fact: NonNullable<Overview['delivery']> }) {
  if (!fact.value) return null
  const age = fact.oldest_at ? waitAge((Date.now() - Date.parse(fact.oldest_at)) / 1000) : ''
  return <More line={[waitingCount(fact.value), age].filter(Boolean).join(' · ')}>
    {waitingReason((fact.reason ?? 'pending') as WaitingMessage['reason'])}
  </More>
}

/** Reach a participant whatever its work, for one that looks stuck after its start too. */
function Write({ member }: { member: Member }) {
  const [open, show] = useState(false)
  return <>
    <Button size="sm" onClick={() => show(true)}>{t('Write')}</Button>
    {open && <MessageAgent to={member} title={t('Write')} close={() => show(false)} />}
  </>
}

function TerminalFact({ fact, agent }: { fact: NonNullable<Overview['terminal']>; agent: string }) {
  if (!fact.value || fact.value === 'no_known_stall') return null
  const since = fact.since ?? ''
  return <More line={<span className="font-medium">{[STALL_WORD[fact.value], stallFor(since)].filter(Boolean).join(' · ')}</span>}>
    <p className="whitespace-pre-wrap">{stallLine({ code: fact.value, since, screen: fact.text ?? '', question: fact.question ?? undefined, agent_id: agent })}</p>
  </More>
}

export function WorkTable({ team, open, view }: { team: TeamView; open?: (session: string) => void; view?: ProjectView }) {
  const [accessAgent, setAccessAgent] = useState<AgentOption>()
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
  const canEditGraph = view ? view.permission(team.id, 'ops_graph').allowed : false
  return <div className="overflow-x-auto">
    <table className="w-full text-12 tabular text-left">
      <caption className="text-13 text-left font-medium mb-4">{t('Who works where')}</caption>
      <thead className={TH}><tr>
        <th className="px-8 py-6">{t('Agent')}</th>
        <th className="px-8 py-6">{t('Role')} · CLI</th>
        <th className="px-8 py-6">{t('Working folder')}</th>
        <th className="px-8 py-6">{t('Branch')}</th>
        <th className="px-8 py-6">{t('Current work')}</th>
        <th className="px-8 py-6">{t('Status')}</th>
        <th className="px-8 py-6">{t('Actions')}</th>
      </tr></thead>
      <tbody>{groups.map(group => {
        const m = group[0]!
        const roleCli = [m.role, m.cli && m.cli !== 'unknown' ? m.cli : undefined, m.model].filter(Boolean).join(' · ')
        const folders = group.map((s, i) => {
          if (!s.workspace) return null
          const kind = placeLabel(s.workspaceKind, sharing.get(s.workspace)?.size)
          return <div key={`${s.seat?.id ?? s.workspace}-${i}`}>{kind && <span className="text-secondary">{kind} · </span>}<code className="text-11">{s.workspace}</code></div>
        }).filter(Boolean)
        const branches = group.map((s, i) => s.overview?.head
          ? <div key={`${s.seat?.id ?? 'head'}-${i}`}><Head facts={s.overview} /></div>
          : s.branch ? <div key={`${s.seat?.id ?? 'branch'}-${i}`}><code className="text-11">{s.branch}</code></div> : null).filter(Boolean)
        const held = heldBy(view?.registry, m.id)
        const resources = [...held.owned.map(r => ({ r, owned: true })), ...held.used.map(r => ({ r, owned: false }))]
        const workItems: ReactNode[] = []
        group.forEach((s, i) => {
          if (view && s.jobs?.length) workItems.push(<Jobs key={`jobs-${s.seat?.id ?? s.id}-${i}`} member={s} team={team} view={view} />)
          else if (s.work) workItems.push(<div key={`work-${s.seat?.id ?? s.id}-${i}`}>{s.work}</div>)
          if (s.overview?.reviews?.length) workItems.push(<Reviews key={`rev-${s.seat?.id ?? s.id}-${i}`} reviews={s.overview.reviews} />)
        })
        if (resources.length) {
          workItems.push(<div key="resources" className="text-11 text-secondary mt-2">
            {resources.map(({ r, owned }) => <div key={r.id}>{!owned && `${t('Uses')} · `}{label(r.kind)} · {r.address}</div>)}
          </div>)
        }
        const waits = group.flatMap(s => s.waits ?? [])
        const quietSeat = group.find(s => typeof s.overview?.quiet_s?.value === 'number')
        const errorSeat = group.find(s => s.overview?.error?.value)
        const statusItems: ReactNode[] = []
        if (m.state) {
          statusItems.push(<div key="state"><span className="font-medium">{label(m.state.status)}</span> <span className="text-secondary"><Stamp at={m.state.at} ago /></span></div>)
        } else if (m.overview?.last_event?.at && !quietSeat) {
          statusItems.push(<div key="last" className="text-secondary"><Stamp at={m.overview.last_event.at} ago /></div>)
        }
        if (quietSeat?.overview?.quiet_s?.value != null) {
          const lastAt = quietSeat.overview.last_event?.at
          statusItems.push(<div key="quiet" title={lastAt ? localTime(lastAt) : undefined}>
            {t('No new events for {time}', { time: duration(quietSeat.overview.quiet_s.value) })}
          </div>)
          if (quietSeat.jobs?.some(job => job.untaken)) {
            statusItems.push(<div key="untaken" className="text-secondary">{t('The assignment is not accepted. Check access to SP tools.')}</div>)
          }
        }
        if (errorSeat?.overview?.error?.value) {
          statusItems.push(<div key="error">{t('Known error')} · {label(errorSeat.overview.error.value)}{errorSeat.overview.error.at && <> · <Stamp at={errorSeat.overview.error.at} ago /></>}</div>)
        }
        if (m.overview?.terminal) {
          const fact = <TerminalFact key="term" fact={m.overview.terminal} agent={m.id} />
          if (m.overview.terminal.value && m.overview.terminal.value !== 'no_known_stall') statusItems.push(fact)
        }
        if (m.overview?.delivery?.value) {
          statusItems.push(<Undelivered key="delivery" fact={m.overview.delivery} />)
        }
        waits.forEach((w, i) => statusItems.push(<Target key={`wait-${i}`} wait={w} />))
        const agentOption = view?.agents.find(a => a.id === m.id)
        return <tr key={m.id} className="border-t border-border-subtle align-top">
          <td className="px-8 py-6 min-w-96 [overflow-wrap:anywhere]">
            <div>{m.terminal && open
              ? <Button variant="link" size="bare" className="font-semibold text-left" onClick={() => open(m.terminal!)}>{m.name}</Button>
              : <strong>{m.name}</strong>}</div>
            {m.replacement && <div className="text-11 text-secondary">{replacementLabel(m.replacement)}</div>}
            {m.name !== m.id && <code className="text-11 text-tertiary">{m.id}</code>}
          </td>
          <td className="px-8 py-6 min-w-96 [overflow-wrap:anywhere]">{roleCli || '—'}</td>
          <td className="px-8 py-6 min-w-96 [overflow-wrap:anywhere]">{folders.length ? folders : '—'}</td>
          <td className="px-8 py-6 min-w-80 [overflow-wrap:anywhere]">{branches.length ? branches : '—'}</td>
          <td className="px-8 py-6 min-w-[160px] [overflow-wrap:anywhere]">{workItems.length ? workItems : '—'}</td>
          <td className="px-8 py-6 min-w-[140px] [overflow-wrap:anywhere]">{statusItems.length ? statusItems : '—'}</td>
          <td className="px-8 py-6 min-w-[120px]">
            <div className="flex flex-wrap gap-4">
              {view && <Write member={m} />}
              {view && m.seat && canEditGraph && <Intake member={m} seat={m.seat} team={team} view={view} />}
              {view && agentOption && <Button size="sm" onClick={() => setAccessAgent(agentOption)}>{t('Role and permissions')}</Button>}
            </div>
          </td>
        </tr>
      })}</tbody>
    </table>
    {view && accessAgent && <Access view={view} agent={accessAgent} close={() => setAccessAgent(undefined)} />}
  </div>
}
