import { known, label, placeLabel, replacementLabel, Revision, localTime, Stamp } from './Display'
import { useState, type ReactNode } from 'react'
import { t, tn } from '../../i18n/scope/aqua'
import { Button } from '../../components/primitives/Button'
import { TH } from '../../components/ui'
import { waitAge, waitingCount, waitingReason, type WaitingMessage } from '../../lib/waitingMessages'
import { DAY_MS } from '../../utils/dateUtils'
import { duration } from '../../utils/format'
import { STALL_WORD, stallFor, stallLine } from '../terminal/stall'
import { Jobs } from './Assignments'
import { Intake } from './Availability'
import { MessageAgent } from './MessageAgent'
import { memberGroups, agentName } from './graphData'
import type { HubView, Member, Overview, ProjectView, TeamView, Wait } from './view'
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

function sourceLabel(source: string) {
  switch (source) {
    case 'cli': return t('CLI data')
    case 'agent': return t('Agent report')
    case 'timer': return t('Elapsed time')
    case 'server': return t('Server data')
    default: return label(source)
  }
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
    {head?.value ? <code title={head.value}>{head.value.slice(0, 7)}</code> : t('SHA unknown')}
    {branch && place?.value && place.value !== branch && <div className="text-secondary">{t('Workspace')} · {t('Branch')} · {short(place.value)}</div>}
  </>
}

/** Silence past the server's threshold replaces the time of the last event, which stays in the tooltip. */
function Activity({ facts }: { facts: Overview }) {
  const { last_event: last, quiet_s: quiet, error } = facts
  const silent = typeof quiet?.value === 'number'
  return <>
    {!last?.at ? t('Unknown') : silent
      ? <span title={[localTime(last.at), sourceLabel(last.source)].join(' · ')}>{t('No new events for {time}', { time: duration(quiet.value!) })}</span>
      : <Stamp at={last.at} ago />}
    {last?.at && <div className="text-secondary">{sourceLabel(silent ? quiet.source : last.source)}</div>}
    {error?.value && <div>{t('Known error')} · {label(error.value)}{error.at && <> · <Stamp at={error.at} ago /></>}</div>}
  </>
}

function Reviews({ reviews }: { reviews: NonNullable<Overview['reviews']> }) {
  return <More line={`${label('review')} · ${reviews.length}`}>
    {reviews.map((r, i) => <div key={i}>R{r.round} · {r.value ? label(r.value) : t('Unknown')} · {sourceLabel(r.source)}<Revision value={r.revision} /></div>)}
  </More>
}

function Target({ wait }: { wait: Wait }) {
  return <>{wait.hidden ? t('Recipient hidden') : wait.target ?? t('Unknown')}
    {wait.reason && <div>{wait.reason}</div>}
    {wait.since && <div className="text-secondary"><Stamp at={wait.since} ago />{wait.source && ' · ' + sourceLabel(wait.source)}</div>}</>
}

function Undelivered({ fact }: { fact: NonNullable<Overview['delivery']> }) {
  if (!fact.value) return <>{fact.value ?? t('Unknown')}</>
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
  if (!fact.value) return <>{t('Not checked recently')}</>
  if (fact.value === 'no_known_stall') return <>{t('No known stalls')}</>
  const since = fact.since ?? ''
  return <More line={<span className="font-medium">{[STALL_WORD[fact.value], stallFor(since)].filter(Boolean).join(' · ')}</span>}>
    <p className="whitespace-pre-wrap">{stallLine({ code: fact.value, since, screen: fact.text ?? '', question: fact.question ?? undefined, agent_id: agent })}</p>
  </More>
}

type Cell = ReactNode[]
interface Column { title: string; source?: string; wide?: boolean; cells: (seats: Member[]) => Cell; shown?: (m: Member) => unknown }

export function WorkTable({ team, open, view }: { team: TeamView; open?: (session: string) => void; view?: ProjectView }) {
  const groups = memberGroups(team)
  if (!groups.length) return null
  const members = groups.flat()
  const observed = members.some(m => m.overview)
  const sharing = new Map<string, Set<string>>()
  for (const m of members) {
    if (m.workspaceKind !== 'project' || !m.workspace) continue
    const users = sharing.get(m.workspace) ?? new Set<string>()
    users.add(m.id)
    sharing.set(m.workspace, users)
  }
  const unknown = t('Unknown')
  // Null is a known nothing and stays blank. Undefined is unknown and says so.
  const waits = (seats: Member[], cell: (w: Wait) => ReactNode) => {
    const all = seats.flatMap(m => m.waits ?? [])
    return all.length ? all.map(cell) : [seats.every(m => m.overview?.waiting) ? null : undefined]
  }
  const columns: Column[] = [
    { title: t('Agent and ID'), cells: ([m]) => [m!.terminal && open
      ? <Button variant="link" size="bare" className="font-semibold" onClick={() => open(m!.terminal!)}>{m!.name}</Button> : m!.name,
    replacementLabel(m!.replacement), m!.id].filter(Boolean) },
    { title: t('CLI and model'), shown: m => (m.cli && m.cli !== 'unknown') || m.model, cells: ([m]) => [m!.cli, m!.model] },
    { title: t('Working folder'), shown: m => m.workspace, cells: seats => seats.map(m => {
      if (!m.workspace) return
      const kind = placeLabel(m.workspaceKind, sharing.get(m.workspace)?.size)
      return kind ? <><span>{kind}</span><div>{m.workspace}</div></> : m.workspace
    }) },
    // Neither the workspace base nor the submitted revision describes current HEAD.
    { title: t('Branch'), source: observed ? 'server' : undefined, shown: m => m.branch || m.overview?.head,
      cells: seats => seats.map(m => m.overview?.head ? <Head facts={m.overview} /> : m.branch) },
    { title: t('Current work'), shown: m => m.work || m.overview?.reviews?.length, cells: seats => seats.flatMap(m => {
      const reviews = m.overview?.reviews
      return [view && m.jobs?.length ? <Jobs member={m} team={team} view={view} /> : m.work || (reviews ? null : undefined), ...(reviews?.length ? [<Reviews reviews={reviews} />] : [])]
    }) },
    { title: t('State'), shown: m => m.state, cells: ([m]) => !m!.state ? [] : m!.overview
      ? [label(m!.state.status), <span className="text-secondary"><Stamp at={m!.state.at} ago /> · {sourceLabel(m!.state.source)}</span>]
      : [label(m!.state.status), sourceLabel(m!.state.source), <Stamp at={m!.state.at} />] },
    ...(observed ? [
      { title: t('Last activity'), cells: seats => seats.map(m => m.overview && <>
        <Activity facts={m.overview} />
        {/* The server reports silence only past its own threshold. */}
        {typeof m.overview.quiet_s?.value === 'number' && m.jobs?.some(job => job.untaken) &&
          <div>{t('The assignment is not accepted. Check access to SP tools.')}</div>}
      </>) },
      { title: t('Waiting for'), shown: m => m.waits?.length, cells: seats => waits(seats, w => <Target wait={w} />) },
    ] satisfies Column[] : [
      { title: t('Wait reason'), shown: m => m.waits?.some(w => w.reason), cells: seats => waits(seats, w => w.reason) },
      { title: t('Waiting for'), shown: m => m.waits?.some(w => w.target), cells: seats => waits(seats, w => w.target) },
    ] satisfies Column[]),
  ]
  // These facts belong to the agent, so its seats share them.
  if (observed) columns.push(
    { title: t('Messages'), source: 'server', wide: true, cells: ([m]) => [m!.overview?.delivery && <Undelivered fact={m!.overview.delivery} />,
      ...(view ? [<Write member={m!} />] : [])] },
    { title: t('Terminal'), source: 'cli', wide: true, cells: ([m]) => [m!.overview?.terminal && <TerminalFact fact={m!.overview.terminal} agent={m!.id} />] })
  const present = columns.filter(c => !c.shown || members.some(c.shown))
  const missing = [...columns.filter(c => !present.includes(c) && !(observed && c.title === t('Waiting for'))).map(c => c.title),
    ...(observed ? [] : ['SHA'])]
  return <div className="overflow-x-auto mt-16">
    <table className="w-full text-12 tabular text-left">
      <caption className="text-13 text-left font-medium">{t('Who works where')}</caption>
      <thead className={TH}><tr>{present.map(c => <th key={c.title} className="px-10 py-6" title={c.source && sourceLabel(c.source)}>{c.title}
        {c.source && <span className="block font-normal text-tertiary">{sourceLabel(c.source)}</span>}</th>)}</tr></thead>
      <tbody>{groups.map(group => <tr key={group[0]!.id} className="border-t border-border-subtle align-top">
        {present.map(c => {
          const values = c.cells(group)
          return <td key={c.title} className={`px-10 py-6 ${c.wide ? 'min-w-[150px] max-w-[260px]' : 'min-w-96'} [overflow-wrap:anywhere]`}>
            {(values.length ? values : [undefined]).map((value, i) => <div key={i}>{value === null ? null
              : value && value !== 'unknown' ? value : <span title={unknown} aria-label={unknown}>—</span>}</div>)}
          </td>
        })}
      </tr>)}</tbody>
    </table>
    {!!missing.length && <p className="text-12 text-secondary">{t('Server has not supplied {fields}', { fields: missing.join(', ') })}</p>}
  </div>
}
