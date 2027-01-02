import { useState, type ReactNode } from 'react'
import { Button } from '../../components/primitives/Button'
import { t } from '../../i18n/scope/aqua'
import { waitAge, waitingCount, waitingReason, type WaitingMessage } from '../../lib/waitingMessages'
import { duration } from '../../utils/format'
import { STALL_WORD, stallFor, stallLine } from '../terminal/stall'
import { label, localTime, placeLabel, Revision, shortRef, Stamp } from './Display'
import { MessageAgent } from './MessageAgent'
import { heldBy } from './registryData'
import type { Member, Overview, ProjectView, Wait } from './view'

/** One line for a quiet fact. What explains a problem opens under it. */
function More({ line, children }: { line: ReactNode; children: ReactNode }) {
  return <details><summary className="cursor-pointer">{line}</summary>{children}</details>
}

/** The branch and commit on disk. The branch recorded with the workspace is named only when it differs. */
function Head({ facts }: { facts: Overview }) {
  const { head, place } = facts
  const branch = head?.ref ?? (head?.value ? 'HEAD' : undefined)
  return <>
    <div>{branch ? shortRef(branch) : t('Unknown')}</div>
    {head?.value && <code title={head.value}>{head.value.slice(0, 7)}</code>}
    {branch && place?.value && place.value !== branch && <div className="text-secondary">{t('Workspace')} · {t('Branch')} · {shortRef(place.value)}</div>}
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
export function Write({ member }: { member: Member }) {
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

function Row({ title, children }: { title: string; children: ReactNode }) {
  return <><dt className="text-secondary">{title}</dt><dd className="m-0 min-w-0 [overflow-wrap:anywhere]">{children}</dd></>
}

/** Everything known about one participant in one place, in full. The graph and the table keep to one line of it. */
export function MemberFacts({ member, view, sharing = 0, over }: {
  member: Member; view?: ProjectView; sharing?: number
  /** Of an archived team: no work goes on there, whatever its agents said last. */
  over?: boolean
}) {
  const { overview, state, waits = [] } = member
  const quiet = overview?.quiet_s?.value
  const last = overview?.last_event?.at
  const kind = placeLabel(member.workspaceKind, sharing)
  const held = heldBy(view?.registry, member.id)
  const resources = [...held.owned.map(r => ({ r, owned: true })), ...held.used.map(r => ({ r, owned: false }))]
  const status = [
    !over && state && <div key="state"><span className="font-medium">{label(state.status)}</span> <span className="text-secondary"><Stamp at={state.at} ago /></span></div>,
    !over && !state && last && quiet == null && <div key="last" className="text-secondary"><Stamp at={last} ago /></div>,
    !over && quiet != null && <div key="quiet" title={last ? localTime(last) : undefined}>{t('No new events for {time}', { time: duration(quiet) })}</div>,
    !over && quiet != null && member.jobs?.some(job => job.untaken) &&
      <div key="untaken" className="text-secondary">{t('The assignment is not accepted. Check access to SP tools.')}</div>,
    overview?.error?.value && <div key="error">{t('Known error')} · {label(overview.error.value)}{overview.error.at && <> · <Stamp at={overview.error.at} ago /></>}</div>,
    !over && overview?.terminal?.value && overview.terminal.value !== 'no_known_stall' && <TerminalFact key="terminal" fact={overview.terminal} agent={member.id} />,
    !!overview?.delivery?.value && <Undelivered key="delivery" fact={overview.delivery} />,
    ...(over ? [] : waits).map((wait, i) => <Target key={'wait' + i} wait={wait} />),
  ].filter(Boolean)
  return <dl className="grid grid-cols-[auto_1fr] gap-x-12 gap-y-6 m-0 text-12">
    {member.workspace && <Row title={t('Working folder')}>{kind && <span className="text-secondary">{kind} · </span>}<code className="text-11">{member.workspace}</code></Row>}
    {overview?.head ? <Row title={t('Branch')}><Head facts={overview} /></Row>
      : member.branch && <Row title={t('Branch')}><code className="text-11">{member.branch}</code></Row>}
    {!!status.length && <Row title={t('Status')}>{status}</Row>}
    {!!overview?.reviews?.length && <Row title={label('review')}><Reviews reviews={overview.reviews} /></Row>}
    {!!resources.length && <Row title={t('Resources')}>{resources.map(({ r, owned }) =>
      <div key={r.id}>{!owned && `${t('Uses')} · `}{label(r.kind)} · {r.address}</div>)}</Row>}
  </dl>
}
